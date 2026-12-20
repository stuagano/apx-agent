"""Bring-your-own per-tenant SQL credentials for row-level filtering (#1295)."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import sys
import time
import types
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from apx_agent import Dependencies, LlmAgent, TenantRefusedError, TenantSqlConfig, TenantToken, sql_tool, tenant_safe
from apx_agent import _tenant_sql
from apx_agent._obo import ApxIdentityError, scope_session_key
from apx_agent._tenant_sql import (
    TenantTokenCache,
    open_tenant_session,
    require_tenant_safe_tools,
    resolve_tenant_id,
    tenant_principal,
)
from tests.test_runtime_targets import ToolModel

HOST = "https://workspace.example.com"
WAREHOUSE = "wh-pinned"


def _cfg(**overrides: Any) -> TenantSqlConfig:
    base: dict[str, Any] = {
        "provider": "fake_tenant_tokens:issue",
        "warehouse_id": WAREHOUSE,
        "trusted_callers": ["gateway-sp"],
    }
    return TenantSqlConfig(**{**base, **overrides})


@pytest.fixture
def issued(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A provider module that issues ``token-<tenant>`` and records each call."""
    calls: list[str] = []
    module = types.ModuleType("fake_tenant_tokens")

    def issue(tenant_id: str) -> str:
        calls.append(tenant_id)
        return f"token-{tenant_id}"

    module.issue = issue  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fake_tenant_tokens", module)
    monkeypatch.setattr(_tenant_sql, "_caches", {})
    # The PAT-only client the tenant token builds; no network in unit tests.
    monkeypatch.setattr("apx_agent._obo.make_obo_workspace_client", lambda obo: SimpleNamespace(
        config=SimpleNamespace(token=obo["user_token"], host=obo["workspace_host"])))
    return calls


@pytest.fixture
def statements(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every statement run_sql would send, with the credential it ran as."""
    sent: list[dict[str, Any]] = []

    def fake_run_sql(ws: Any, sql: str, *, warehouse_id: str | None = None, warm_up: bool = True) -> list[dict[str, Any]]:
        sent.append({"token": ws.config.token, "host": ws.config.host, "sql": sql,
                     "warehouse_id": warehouse_id, "warm_up": warm_up})
        return [{"n": 1}]

    monkeypatch.setattr("apx_agent._sql.run_sql", fake_run_sql)
    return sent


# --- provider cache ----------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_cache_isolates_tenants_and_reuses_fresh_tokens() -> None:
    calls: list[str] = []

    def provider(tenant_id: str) -> TenantToken:
        calls.append(tenant_id)
        return TenantToken(f"t-{tenant_id}-{len(calls)}", expires_at=2000.0)

    cache = TenantTokenCache(provider, refresh_before_s=60, default_ttl_s=300, max_tenants=8, clock=_Clock())
    assert cache.token("acme") == "t-acme-1"
    assert cache.token("globex") == "t-globex-2"
    assert cache.token("acme") == "t-acme-1"
    # Exact keys: a near-miss tenant id is a different tenant.
    assert cache.token("acme ") == "t-acme -3"
    assert calls == ["acme", "globex", "acme "]


def test_cache_refreshes_before_expiry_and_bounds_tenants() -> None:
    clock = _Clock()
    calls: list[str] = []

    def provider(tenant_id: str) -> TenantToken:
        calls.append(tenant_id)
        return TenantToken(f"t{len(calls)}", expires_at=clock.now + 120)

    cache = TenantTokenCache(provider, refresh_before_s=60, default_ttl_s=300, max_tenants=2, clock=clock)
    assert cache.token("a") == "t1"
    clock.now += 59  # 61s left: still fresh
    assert cache.token("a") == "t1"
    clock.now += 2  # 59s left: refresh before it expires
    assert cache.token("a") == "t2"
    cache.token("b")
    cache.token("c")  # evicts least-recently-used "a"
    assert cache.token("a") == "t5"
    assert calls == ["a", "a", "b", "c", "a"]


def test_bare_string_token_uses_default_ttl() -> None:
    clock = _Clock()
    cache = TenantTokenCache(lambda t: f"s-{clock.now}", refresh_before_s=10, default_ttl_s=100, max_tenants=4, clock=clock)
    first = cache.token("a")
    clock.now += 89
    assert cache.token("a") == first
    clock.now += 2
    assert cache.token("a") != first


@pytest.mark.parametrize("issued_value", ["", None, TenantToken("tok", expires_at=999.0)])
def test_unusable_or_expired_token_refuses(issued_value: Any) -> None:
    cache = TenantTokenCache(lambda t: issued_value, refresh_before_s=0, default_ttl_s=10, max_tenants=1, clock=_Clock())
    with pytest.raises(TenantRefusedError):
        cache.token("a")


def test_provider_failure_refuses_without_leaking_token_or_tenant(caplog: pytest.LogCaptureFixture) -> None:
    def provider(tenant_id: str) -> str:
        raise ConnectionError("upstream down")

    cache = TenantTokenCache(provider, refresh_before_s=0, default_ttl_s=10, max_tenants=1)
    with pytest.raises(TenantRefusedError, match="provider failed") as info:
        cache.token("acme-secret-tenant")
    assert "acme-secret-tenant" not in str(info.value)

    ok = TenantTokenCache(lambda t: "raw-token-value", refresh_before_s=0, default_ttl_s=10, max_tenants=1)
    with caplog.at_level(logging.DEBUG, logger="apx_agent._tenant_sql"):
        ok.token("acme-secret-tenant")
    assert "raw-token-value" not in caplog.text
    assert "acme-secret-tenant" not in caplog.text
    assert "tenant hash" in caplog.text


# --- trusted tenant id ------------------------------------------------------


def test_tenant_id_requires_a_trusted_upstream_caller() -> None:
    cfg = _cfg()
    with pytest.raises(TenantRefusedError, match="authenticated upstream caller"):
        resolve_tenant_id(cfg, callers=[None, ""], fields={"tenant_id": "acme"})
    with pytest.raises(TenantRefusedError, match="not in tenant_sql.trusted_callers"):
        resolve_tenant_id(cfg, callers=["someone-else"], fields={"tenant_id": "acme"})
    assert resolve_tenant_id(cfg, callers=["x", "gateway-sp"], fields={"tenant_id": "acme"}) == "acme"


@pytest.mark.parametrize("fields", [None, {}, {"tenant_id": None}])
def test_missing_tenant_refuses(fields: Any) -> None:
    with pytest.raises(TenantRefusedError, match="requires 'tenant_id'"):
        resolve_tenant_id(_cfg(), callers=["gateway-sp"], fields=fields)


@pytest.mark.parametrize("tenant", ["", "../etc", "a b", 42, "x" * 200])
def test_pattern_mismatch_refuses(tenant: Any) -> None:
    with pytest.raises(TenantRefusedError, match="tenant_pattern"):
        resolve_tenant_id(_cfg(), callers=["gateway-sp"], fields={"tenant_id": tenant})


def test_header_source_and_conflict() -> None:
    cfg = _cfg(tenant_header="X-Tenant")
    assert resolve_tenant_id(cfg, callers=["gateway-sp"], fields={}, header_value="acme") == "acme"
    with pytest.raises(TenantRefusedError, match="two different tenants"):
        resolve_tenant_id(cfg, callers=["gateway-sp"], fields={"tenant_id": "a"}, header_value="b")


# --- request header reading (shared by the two request resolvers) ------------


def _stub_resolver(
    seen: list[dict[str, Any]], result: Any
) -> Any:
    def resolver(cfg: Any, **kw: Any) -> Any:
        seen.append(kw)
        return result

    return resolver


def test_request_tenant_reads_forwarded_callers(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(_tenant_sql, "resolve_tenant_id", _stub_resolver(seen, "acme"))
    cfg = _cfg()
    headers = {"X-Forwarded-User": "gw-1", "X-Forwarded-Email": "gateway-sp"}
    assert _tenant_sql.resolve_request_tenant_id(cfg, headers, {}) == "acme"
    assert seen == [{"callers": ("gw-1", "gateway-sp"), "fields": {}, "header_value": None}]


def test_request_tenant_reads_configured_tenant_header(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(_tenant_sql, "resolve_tenant_id", _stub_resolver(seen, "acme"))
    cfg = _cfg(tenant_header="X-Tenant")
    headers = {"X-Forwarded-Email": "gateway-sp", "X-Tenant": "acme"}
    assert _tenant_sql.resolve_request_tenant_id(cfg, headers, None) == "acme"
    assert seen == [{"callers": (None, "gateway-sp"), "fields": None, "header_value": "acme"}]


def test_request_optional_tenant_shares_header_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(_tenant_sql, "resolve_optional_tenant_id", _stub_resolver(seen, None))
    cfg = _cfg()
    headers = {"X-Forwarded-User": "gw-1", "X-Forwarded-Email": "gateway-sp"}
    fields = {"tenant_id": "acme"}
    assert _tenant_sql.resolve_optional_request_tenant_id(cfg, headers, fields) is None
    assert seen == [{"callers": ("gw-1", "gateway-sp"), "fields": fields, "header_value": None}]


# --- config -----------------------------------------------------------------


@pytest.mark.parametrize("bad", [
    {"warehouse_id": ""},
    {"trusted_callers": []},
    {"provider": "no_colon"},
    {"tenant_pattern": "("},
    {"unknown_key": 1},
])
def test_config_rejects_incomplete_tenant_mode(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _cfg(**bad)


@pytest.mark.parametrize("bad", [
    {"views": ["main.tenant_view"]},
    {"base_tables": ["main..orders"]},
    {"views": ["main.s.orders"], "base_tables": ["main.s.orders"]},
])
def test_config_rejects_bad_view_and_base_table_names(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _cfg(**bad)


def test_config_requires_pinned_warehouse() -> None:
    with pytest.raises(ValidationError, match="warehouse_id"):
        TenantSqlConfig(provider="m:f", trusted_callers=["a"])  # type: ignore[call-arg]


def test_agent_setting_and_toml_block_validate() -> None:
    from apx_agent._models import AgentConfig

    # Generated agent.py passes the block as a dict.
    agent = LlmAgent(name="t", tools=[sql_tool(tenant=True)],
                     tenant_sql={"provider": "m:f", "warehouse_id": WAREHOUSE, "trusted_callers": ["gw"]})  # type: ignore[arg-type]
    assert isinstance(agent.tenant_sql, TenantSqlConfig)
    config = AgentConfig.model_validate({"name": "t", "tenant_sql": {
        "provider": "m:f", "warehouse_id": WAREHOUSE, "trusted_callers": ["gw"]}})
    assert config.tenant_sql is not None and config.tenant_sql.warehouse_id == WAREHOUSE


# --- compile-time tool refusal ------------------------------------------------


def _user_tool(query: str, ws: Dependencies.UserClient) -> str:
    """Uses the per-user client."""
    return query


def _service_tool(query: str, ws: Dependencies.Client) -> str:
    """Uses the app service principal."""
    return query


def _sql_tool_user(query: str, sql: Dependencies.Sql) -> str:
    """Uses the per-user SQL runner."""
    return query


def _model_sets_tenant(query: str, tenant_id: str, sql: Dependencies.TenantSql) -> str:
    """Would let the model pick the tenant."""
    return query


@pytest.mark.parametrize("tool", [_user_tool, _service_tool, _sql_tool_user])
def test_tools_that_cannot_use_tenant_credentials_fail_at_compile(tool: Any) -> None:
    from apx_agent import compile_to_langgraph

    agent = LlmAgent(name="t", tools=[tool], tenant_sql=_cfg())
    with pytest.raises(ValueError, match="cannot use per-tenant credentials"):
        require_tenant_safe_tools(agent, _cfg())
    with pytest.raises(ValueError, match="refused in tenant mode"):
        compile_to_langgraph(agent, ws=MagicMock(), service_ws=MagicMock(), model="m")


def test_tenant_safe_marker_and_pure_tools_are_allowed() -> None:
    def pure(x: str) -> str:
        """No credentials."""
        return x

    def vetted(query: str, ws: Dependencies.UserClient) -> str:
        """Reviewed: reads no tenant data."""
        return query

    agent = LlmAgent(name="t", tools=[sql_tool(tenant=True), pure, tenant_safe(vetted)])
    require_tenant_safe_tools(agent, _cfg())


def test_model_cannot_set_the_tenant() -> None:
    from apx_agent._inspection import _inspect_tool_fn

    tool = sql_tool(tenant=True)
    assert list(_inspect_tool_fn(tool).plain_params) == ["query"]
    def marked(query: str, tenant: str) -> str:
        """Marked tenant-safe, but still lets the model pick the tenant."""
        return query

    for fn in (_model_sets_tenant, tenant_safe(marked)):
        with pytest.raises(ValueError, match="exposes tenant parameter"):
            require_tenant_safe_tools(LlmAgent(name="t", tools=[fn]), _cfg())


def test_sub_agents_refused_in_tenant_mode() -> None:
    agent = LlmAgent(name="t", tools=[sql_tool(tenant=True)], sub_agents=["https://peer.example.com"])
    with pytest.raises(ValueError, match="sub-agent"):
        require_tenant_safe_tools(agent, _cfg())


def test_sql_tool_tenant_rejects_its_own_warehouse() -> None:
    with pytest.raises(ValueError, match="tenant_sql.warehouse_id"):
        sql_tool(tenant=True, warehouse_id="other")


# --- refusal stub: no fallback ----------------------------------------------


@pytest.mark.parametrize("fallback_env", [None, "true"])
def test_missing_tenant_refuses_and_never_runs_sql(
    fallback_env: str | None, statements: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from apx_agent._compile import CompileContext, _make_langchain_tool

    monkeypatch.setenv("DATABRICKS_APP_NAME", "app")
    if fallback_env is not None:
        monkeypatch.setenv("APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK", fallback_env)
    user_ws, service_ws = MagicMock(name="user_ws"), MagicMock(name="service_ws")
    ctx = CompileContext(service_ws=service_ws, user_ws=user_ws, model="m", tenant_mode=True, tenant=None)
    tool = _make_langchain_tool(sql_tool(tenant=True), ctx)
    with pytest.raises(ApxIdentityError, match="requires a resolved tenant"):
        tool.invoke({"query": "SELECT 1"})
    assert statements == []
    user_ws.statement_execution.execute_statement.assert_not_called()
    service_ws.statement_execution.execute_statement.assert_not_called()


def test_tenant_sql_runs_as_tenant_token_on_pinned_warehouse(
    issued: list[str], statements: list[dict[str, Any]],
) -> None:
    from apx_agent._compile import CompileContext, _make_langchain_tool

    user_ws = MagicMock(name="user_ws")
    tenant = open_tenant_session(_cfg(), "acme", host=HOST)
    assert tenant.ws is not user_ws
    ctx = CompileContext(service_ws=MagicMock(), user_ws=user_ws, model="m", tenant_mode=True, tenant=tenant)
    result = _make_langchain_tool(sql_tool(tenant=True), ctx).invoke({"query": "SELECT * FROM v"})
    assert result["rows"] == [{"n": 1}]
    assert statements == [{"token": "token-acme", "host": HOST, "sql": "SELECT * FROM v",
                           "warehouse_id": WAREHOUSE, "warm_up": False}]
    user_ws.statement_execution.execute_statement.assert_not_called()


def test_open_session_refuses_without_host(issued: list[str]) -> None:
    with pytest.raises(TenantRefusedError, match="workspace host"):
        open_tenant_session(_cfg(), "acme", host=None)
    assert issued == []


# --- session and memory keys ------------------------------------------------


def test_session_keys_include_the_tenant() -> None:
    raw = {"session_id": "s1", "thread_id": "t1"}
    a = scope_session_key(raw, "gateway-sp", "acme")
    b = scope_session_key(raw, "gateway-sp", "globex")
    plain = scope_session_key(raw, "gateway-sp")
    assert a is not None and b is not None and plain is not None
    assert a["session_id"] != b["session_id"] != plain["session_id"]
    assert a["thread_id"] != b["thread_id"]
    assert scope_session_key(raw, "gateway-sp", "acme") == a
    assert tenant_principal("a", "b") != tenant_principal("a\", \"b", "")


def test_memory_principal_is_tenant_scoped(issued: list[str]) -> None:
    from apx_agent._compile import CompileContext, _resolve_deps_for_fn

    def remember(note: str, principal: Dependencies.Principal) -> str:
        """Memory-style tool keyed by principal."""
        return note

    headers = SimpleNamespace(user_id="gateway-sp")
    acme = open_tenant_session(_cfg(), "acme", host=HOST)
    ctx = CompileContext(service_ws=None, user_ws=None, model="m", headers=headers, tenant_mode=True, tenant=acme)
    assert _resolve_deps_for_fn(remember, ctx) == {"principal": tenant_principal("gateway-sp", "acme")}
    no_tenant = CompileContext(service_ws=None, user_ws=None, model="m", headers=headers, tenant_mode=True)
    assert _resolve_deps_for_fn(remember, no_tenant) == {"principal": None}


# --- durable agent server, end to end ----------------------------------------


@pytest.fixture
def durable(monkeypatch: pytest.MonkeyPatch, issued: list[str], statements: list[dict[str, Any]]) -> Any:
    from databricks_agentkit.runtime.auth import RequestAuthContext
    from langgraph.checkpoint.memory import InMemorySaver

    from apx_agent._durable_agent import compile_durable_handlers

    def record(value: str, sql: Dependencies.TenantSql) -> str:
        """Record a value through tenant SQL."""
        sql(f"SELECT '{value}'")
        return value

    monkeypatch.setattr("apx_agent._compile._build_chat_databricks", lambda *a, **k: ToolModel())
    service_ws = MagicMock(name="service_ws")
    service_ws.config.host = HOST
    caller = MagicMock(name="caller_ws")
    caller.current_user.me.return_value = SimpleNamespace(id="42", user_name="gateway-sp")
    monkeypatch.setattr(RequestAuthContext, "client_for", lambda self, mode: caller)
    agent = LlmAgent(name="tenants", tools=[record], tenant_sql=_cfg())
    handlers = compile_durable_handlers(agent, model="test", service_ws=service_ws, checkpointer=InMemorySaver())

    def invoke(value: Any, *, session: str = "same") -> Any:
        context = SimpleNamespace(request_auth=RequestAuthContext(token=None, principal="42", local=True),
                                  session_id=session, is_recovery=False, invocation_id="inv")

        async def run() -> Any:
            return await handlers.invoke(value, context)

        return asyncio.run(run())

    return SimpleNamespace(invoke=invoke, caller=caller, handlers=handlers, service_ws=service_ws)


MESSAGES = [{"role": "user", "content": "record"}]


def test_durable_runs_sql_as_the_tenant(durable: Any, statements: list[dict[str, Any]]) -> None:
    result = durable.invoke({"messages": MESSAGES, "tenant_id": "acme"})
    assert result["status"] == "completed"
    assert [s["token"] for s in statements] == ["token-acme"]
    assert statements[0]["warehouse_id"] == WAREHOUSE
    durable.service_ws.statement_execution.execute_statement.assert_not_called()
    durable.caller.statement_execution.execute_statement.assert_not_called()


@pytest.mark.parametrize("value", [MESSAGES, {"messages": MESSAGES}, {"messages": MESSAGES, "tenant_id": "bad tenant"}])
def test_durable_missing_or_bad_tenant_refuses_before_sql(
    durable: Any, value: Any, statements: list[dict[str, Any]], issued: list[str],
) -> None:
    with pytest.raises(TenantRefusedError):
        durable.invoke(value)
    assert statements == [] and issued == []


def test_durable_untrusted_caller_refused(durable: Any, statements: list[dict[str, Any]]) -> None:
    durable.caller.current_user.me.return_value = SimpleNamespace(id="7", user_name="someone-else")
    with pytest.raises(TenantRefusedError, match="trusted_callers"):
        durable.invoke({"messages": MESSAGES, "tenant_id": "acme"})
    assert statements == []


def test_durable_provider_failure_does_not_fall_back(
    durable: Any, statements: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(tenant_id: str) -> str:
        raise RuntimeError("provider down")

    monkeypatch.setattr(sys.modules["fake_tenant_tokens"], "issue", broken)
    monkeypatch.setenv("APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK", "true")
    with pytest.raises(TenantRefusedError, match="provider failed"):
        durable.invoke({"messages": MESSAGES, "tenant_id": "acme"})
    assert statements == []


def test_durable_threads_are_isolated_per_tenant(durable: Any) -> None:
    acme = durable.invoke({"messages": MESSAGES, "tenant_id": "acme"})
    globex = durable.invoke({"messages": MESSAGES, "tenant_id": "globex"})
    again = durable.invoke({"messages": MESSAGES, "tenant_id": "acme"})
    assert acme["checkpoint"]["thread_id"] != globex["checkpoint"]["thread_id"]
    assert acme["checkpoint"]["thread_id"] == again["checkpoint"]["thread_id"]


def test_durable_history_refused_in_tenant_mode(durable: Any) -> None:
    with pytest.raises(TenantRefusedError, match="history"):
        durable.handlers.history("same", None)


def test_durable_startup_refuses_unsupported_tools() -> None:
    from apx_agent._durable_agent import compile_durable_handlers

    agent = LlmAgent(name="t", tools=[_user_tool], tenant_sql=_cfg())
    with pytest.raises(ValueError, match="refused in tenant mode"):
        compile_durable_handlers(agent, model="m", service_ws=MagicMock())


# --- responses agent: caller comes only from proxy headers ------------------


def test_responses_caller_is_read_only_from_proxy_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import _responses_agent

    agent = LlmAgent(name="t", tools=[sql_tool(tenant=True)], tenant_sql=_cfg(tenant_header="X-Tenant"))
    monkeypatch.setattr(_responses_agent, "_request_headers", lambda: {})
    with pytest.raises(TenantRefusedError, match="authenticated upstream caller"):
        _responses_agent._request_tenant_id(agent, {"tenant_id": "acme", "user_id": "gateway-sp"})
    monkeypatch.setattr(_responses_agent, "_request_headers",
                        lambda: {"X-Forwarded-Email": "gateway-sp", "X-Tenant": "acme"})
    assert _responses_agent._request_tenant_id(agent, {}) == "acme"
    assert _responses_agent._request_tenant_id(LlmAgent(name="off"), {"tenant_id": "acme"}) is None


# --- direct /tools/<name> routes and MCP dispatch (#1297) -----------------------

GATEWAY = {"X-Forwarded-User": "gw-1", "X-Forwarded-Email": "gateway-sp"}


def record(value: str, sql: Dependencies.TenantSql) -> str:
    """Record a value through tenant SQL."""
    sql(f"SELECT '{value}'")
    return value


def whoami(principal: Dependencies.Principal) -> str | None:
    """Return the memory principal."""
    return principal


async def _served_tools(*tools: Any, **cfg: Any) -> Any:
    from fastapi import FastAPI

    from apx_agent import AgentConfig, setup_agent

    app = FastAPI()
    app.state.workspace_client = SimpleNamespace(config=SimpleNamespace(host=HOST))
    agent = LlmAgent(tools=list(tools), tenant_sql=_cfg(**cfg))
    ctx = await setup_agent(app, agent, AgentConfig(name="tenants", api_prefix="/api"))
    return SimpleNamespace(app=app, ctx=ctx)


@pytest.fixture
async def tools_app(issued: list[str], statements: list[dict[str, Any]]) -> Any:
    return await _served_tools(record, whoami, tenant_header="X-Tenant")


async def _post_tool(app: Any, name: str, body: dict[str, Any], headers: dict[str, str]) -> Any:
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://internal") as client:
        return await client.post(f"/api/tools/{name}", json=body, headers=headers)


@pytest.mark.asyncio
async def test_tool_route_runs_as_the_tenant_token(tools_app: Any, statements: list[dict[str, Any]]) -> None:
    # A user OBO token on the request is ignored: tenant SQL never runs as user_ws.
    headers = {**GATEWAY, "X-Tenant": "acme", "X-Forwarded-Access-Token": "user-token"}
    resp = await _post_tool(tools_app.app, "record", {"value": "x"}, headers)
    assert resp.status_code == 200, resp.text
    assert statements == [{"token": "token-acme", "host": HOST, "sql": "SELECT 'x'",
                           "warehouse_id": WAREHOUSE, "warm_up": False}]


@pytest.mark.asyncio
@pytest.mark.parametrize(("headers", "reason"), [
    ({"X-Tenant": "acme"}, "authenticated upstream caller"),
    ({"X-Forwarded-Email": "someone-else", "X-Tenant": "acme"}, "trusted_callers"),
    (GATEWAY, "requires 'tenant_id'"),
    ({**GATEWAY, "X-Tenant": "bad tenant"}, "tenant_pattern"),
])
async def test_tool_route_refuses_before_sql_with_no_fallback(
    tools_app: Any, headers: dict[str, str], reason: str, statements: list[dict[str, Any]],
    issued: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABRICKS_APP_NAME", "app")
    monkeypatch.setenv("APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK", "true")
    resp = await _post_tool(tools_app.app, "record", {"value": "x"}, {**headers, "X-Forwarded-Access-Token": "t"})
    assert resp.status_code == 403 and reason in resp.text
    assert statements == [] and issued == []


@pytest.mark.asyncio
async def test_tool_route_body_cannot_name_the_tenant(tools_app: Any, statements: list[dict[str, Any]]) -> None:
    resp = await _post_tool(tools_app.app, "record", {"value": "x", "tenant_id": "acme"}, GATEWAY)
    assert resp.status_code == 403
    resp = await _post_tool(tools_app.app, "record", {"value": "x", "tenant_id": "globex"},
                            {**GATEWAY, "X-Tenant": "acme"})
    assert resp.status_code == 200
    assert [s["token"] for s in statements] == ["token-acme"]


@pytest.mark.asyncio
async def test_tool_route_provider_failure_refuses(
    tools_app: Any, statements: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(tenant_id: str) -> str:
        raise RuntimeError("provider down")

    monkeypatch.setattr(sys.modules["fake_tenant_tokens"], "issue", broken)
    monkeypatch.setenv("APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK", "true")
    resp = await _post_tool(tools_app.app, "record", {"value": "x"}, {**GATEWAY, "X-Tenant": "acme"})
    assert resp.status_code == 403 and "provider failed" in resp.text
    assert statements == []


@pytest.mark.asyncio
async def test_tool_route_without_a_tenant_header_refuses(
    issued: list[str], statements: list[dict[str, Any]],
) -> None:
    served = await _served_tools(record)
    resp = await _post_tool(served.app, "record", {"value": "x"}, {**GATEWAY, "X-Tenant": "acme"})
    assert resp.status_code == 403 and "tenant_header" in resp.text
    assert statements == [] and issued == []


@pytest.mark.asyncio
async def test_tool_route_tenant_sql_without_tenant_mode_refuses(statements: list[dict[str, Any]]) -> None:
    from fastapi import FastAPI

    from apx_agent import AgentConfig, setup_agent

    app = FastAPI()
    await setup_agent(app, LlmAgent(tools=[record]), AgentConfig(name="plain", api_prefix="/api"))
    resp = await _post_tool(app, "record", {"value": "x"}, GATEWAY)
    assert resp.status_code == 403 and "needs tenant_sql" in resp.text
    assert statements == []


@pytest.mark.asyncio
async def test_tool_route_principal_is_tenant_scoped(tools_app: Any) -> None:
    acme = await _post_tool(tools_app.app, "whoami", {}, {**GATEWAY, "X-Tenant": "acme"})
    globex = await _post_tool(tools_app.app, "whoami", {}, {**GATEWAY, "X-Tenant": "globex"})
    assert acme.json() == tenant_principal("gw-1", "acme")
    assert globex.json() == tenant_principal("gw-1", "globex")
    assert (await _post_tool(tools_app.app, "whoami", {}, GATEWAY)).status_code == 403


@pytest.mark.asyncio
async def test_tool_routes_refuse_unsupported_tools_at_startup() -> None:
    with pytest.raises(ValueError, match="refused in tenant mode"):
        await _served_tools(_user_tool, tenant_header="X-Tenant")


@pytest.mark.asyncio
async def test_mcp_dispatch_carries_the_tenant(tools_app: Any, statements: list[dict[str, Any]]) -> None:
    from mcp.types import CallToolRequest, CallToolRequestParams

    from apx_agent._mcp import _build_mcp_components, mcp_tenant_headers, set_mcp_auth

    server = _build_mcp_components(tools_app.ctx, tools_app.app, "/api").server

    async def call(tenant_headers: dict[str, str] | None) -> str:
        set_mcp_auth("", "", "gateway-sp", tenant_headers)
        request = CallToolRequest(method="tools/call",
                                  params=CallToolRequestParams(name="record", arguments={"value": "m"}))
        return (await server.request_handlers[CallToolRequest](request)).root.content[0].text

    assert "403" not in await call({"X-Forwarded-User": "gw-1", "X-Tenant": "acme"})
    assert "403" in await call(None)
    assert [s["token"] for s in statements] == ["token-acme"]

    inbound = SimpleNamespace(app=tools_app.app, headers={**GATEWAY, "X-Tenant": "acme", "Other": "x"})
    assert mcp_tenant_headers(inbound) == {"X-Forwarded-User": "gw-1", "X-Tenant": "acme"}
    tools_app.ctx.agent.tenant_sql = None
    assert mcp_tenant_headers(inbound) is None


# --- ChatAgent (#1297) -------------------------------------------------------


@pytest.fixture
def chat(monkeypatch: pytest.MonkeyPatch, issued: list[str], statements: list[dict[str, Any]]) -> Any:
    from langgraph.checkpoint.memory import InMemorySaver

    from apx_agent import _chat_agent
    from apx_agent._defaults import DatabricksAppsHeaders

    monkeypatch.setattr("apx_agent._compile._build_chat_databricks", lambda *a, **k: ToolModel())
    service_ws = MagicMock(name="service_ws")
    service_ws.config.host = HOST
    user_ws = MagicMock(name="user_ws")

    def auth(custom_inputs: dict[str, Any] | None) -> Any:
        user_id = (custom_inputs or {}).get("user_id")
        headers = DatabricksAppsHeaders(host=None, user_name=None, user_id=user_id,
                                        user_email=None, request_id=None, token=None)
        return _chat_agent._WsAndHeaders(user_ws=user_ws, service_ws=service_ws, headers=headers)

    monkeypatch.setattr(_chat_agent, "_resolve_ws_and_headers", auth)
    saver = InMemorySaver()

    def agent(*tools: Any) -> Any:
        return LlmAgent(name="tenants", tools=list(tools) if tools else [record], tenant_sql=_cfg())

    def build(*tools: Any) -> Any:
        return _chat_agent.chat_agent_for(agent(*tools), model="test", checkpointer=saver)

    return SimpleNamespace(agent=agent, build=build, saver=saver, user_ws=user_ws, service_ws=service_ws)


def _turn(chat_agent: Any, custom_inputs: dict[str, Any] | None, headers: dict[str, str] = GATEWAY) -> Any:
    from mlflow.types.agent import ChatAgentMessage

    from apx_agent._tenant_sql import trusted_request_headers

    with trusted_request_headers(headers):
        return chat_agent.predict([ChatAgentMessage(role="user", content="record")], custom_inputs=custom_inputs)


def test_chat_runs_sql_as_the_tenant(chat: Any, statements: list[dict[str, Any]]) -> None:
    _turn(chat.build(), {"tenant_id": "acme", "session_id": "s", "user_id": "gw-1", "user_token": "user-token"})
    assert statements == [{"token": "token-acme", "host": HOST, "sql": "SELECT 'proof'",
                           "warehouse_id": WAREHOUSE, "warm_up": False}]
    chat.user_ws.statement_execution.execute_statement.assert_not_called()
    chat.service_ws.statement_execution.execute_statement.assert_not_called()


@pytest.mark.parametrize(("custom_inputs", "headers", "reason"), [
    ({"tenant_id": "acme"}, {}, "authenticated upstream caller"),
    # custom_inputs cannot name the upstream caller.
    ({"tenant_id": "acme", "user_id": "gateway-sp", "user_email": "gateway-sp"}, {}, "authenticated upstream caller"),
    ({"tenant_id": "acme"}, {"X-Forwarded-Email": "someone-else"}, "trusted_callers"),
    ({"session_id": "s"}, GATEWAY, "requires 'tenant_id'"),
    (None, GATEWAY, "requires 'tenant_id'"),
    ({"tenant_id": "bad tenant"}, GATEWAY, "tenant_pattern"),
])
def test_chat_refuses_before_sql_with_no_fallback(
    chat: Any, custom_inputs: Any, headers: dict[str, str], reason: str,
    statements: list[dict[str, Any]], issued: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABRICKS_APP_NAME", "app")
    monkeypatch.setenv("APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK", "true")
    with pytest.raises(TenantRefusedError, match=reason):
        _turn(chat.build(), custom_inputs, headers)
    assert statements == [] and issued == []


def test_chat_outside_a_served_route_refuses(chat: Any, statements: list[dict[str, Any]]) -> None:
    from mlflow.types.agent import ChatAgentMessage

    with pytest.raises(TenantRefusedError, match="authenticated upstream caller"):
        chat.build().predict([ChatAgentMessage(role="user", content="record")],
                             custom_inputs={"tenant_id": "acme", "user_id": "gateway-sp"})
    assert statements == []


def test_chat_provider_failure_refuses(
    chat: Any, statements: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(tenant_id: str) -> str:
        raise RuntimeError("provider down")

    monkeypatch.setattr(sys.modules["fake_tenant_tokens"], "issue", broken)
    monkeypatch.setenv("APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK", "true")
    with pytest.raises(TenantRefusedError, match="provider failed"):
        _turn(chat.build(), {"tenant_id": "acme"})
    assert statements == []


def test_chat_refuses_unsupported_tools(chat: Any, statements: list[dict[str, Any]]) -> None:
    for tool in (_user_tool, _model_sets_tenant):
        with pytest.raises(ValueError, match="refused in tenant mode"):
            _turn(chat.build(tool), {"tenant_id": "acme"})
    assert statements == []


def test_chat_sessions_and_memory_are_tenant_scoped(chat: Any) -> None:
    seen: list[str | None] = []

    def record(value: str, principal: Dependencies.Principal) -> str:
        """Record the memory principal."""
        seen.append(principal)
        return value

    agent = chat.build(record)
    for tenant in ("acme", "globex", "acme"):
        _turn(agent, {"tenant_id": tenant, "session_id": "same", "user_id": "gw-1"})
    threads = {c.config["configurable"]["thread_id"] for c in chat.saver.list(None)}
    assert len(threads) == 2 and "same" not in threads
    assert seen == [tenant_principal("gw-1", "acme"), tenant_principal("gw-1", "globex"),
                    tenant_principal("gw-1", "acme")]
    with pytest.raises(TenantRefusedError):
        agent.thread_interrupt("same", {"user_id": "gw-1"})


def test_invocations_route_end_to_end(chat: Any, statements: list[dict[str, Any]]) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apx_agent import AgentConfig
    from apx_agent._invocations import mount_invocations_route

    app = FastAPI()
    assert mount_invocations_route(app, chat.agent(), AgentConfig(name="tenants", model="test"),
                                   checkpointer=chat.saver)
    client = TestClient(app)
    body = {"messages": [{"role": "user", "content": "record"}], "custom_inputs": {"tenant_id": "acme"}}
    assert client.post("/invocations", json=body, headers=GATEWAY).status_code == 200
    streamed = client.post("/invocations", json={**body, "stream": True}, headers=GATEWAY)
    assert streamed.status_code == 200 and "TenantRefusedError" not in streamed.text
    assert [s["token"] for s in statements] == ["token-acme", "token-acme"]

    denied = client.post("/invocations", json=body, headers={"X-Forwarded-Email": "someone-else"})
    assert denied.status_code == 403 and "trusted_callers" in denied.text
    # A body user_id is overwritten by the proxy and never trusted on its own.
    spoofed = {**body, "custom_inputs": {"tenant_id": "acme", "user_id": "gateway-sp"}}
    assert client.post("/invocations", json=spoofed).status_code == 403
    stream_denied = client.post("/invocations", json={**body, "stream": True})
    assert "TenantRefusedError" in stream_denied.text
    assert len(statements) == 2


def test_a2a_route_stays_fail_closed(chat: Any, statements: list[dict[str, Any]], issued: list[str]) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apx_agent import AgentConfig
    from apx_agent._a2a import mount_a2a_route

    app = FastAPI()
    assert mount_a2a_route(app, chat.agent(), AgentConfig(name="tenants", model="test"), checkpointer=chat.saver)
    message = {"role": "user", "parts": [{"kind": "text", "text": "record"}], "messageId": "u1"}
    resp = TestClient(app).post("/", headers=GATEWAY, json={
        "jsonrpc": "2.0", "id": 1, "method": "message/send", "params": {"message": message}})
    task = resp.json()["result"]
    assert task["status"]["state"] == "failed"
    assert "upstream caller" in task["status"]["message"]["parts"][0]["text"]
    assert statements == [] and issued == []


# --- built-in custom-claim provider (#1446) -------------------------------------


def _jwt(claim: str | None) -> str:
    """An unsigned JWT-shaped token carrying ``custom.claim``, like the real endpoint's."""
    def seg(obj: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    payload: dict[str, Any] = {"sub": "app-sp"}
    if claim is not None:
        payload["custom"] = {"claim": claim}
    return f"{seg({'alg': 'none'})}.{seg(payload)}.sig"


def _builtin_cfg(**overrides: Any) -> TenantSqlConfig:
    from apx_agent._models import CUSTOM_CLAIM_PROVIDER

    return _cfg(provider=CUSTOM_CLAIM_PROVIDER, **overrides)


@pytest.fixture
def oidc(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """A fake OIDC token endpoint, with the SDK config holding SP credentials."""
    calls: list[dict[str, Any]] = []

    def fake(url: str, data: dict[str, str], auth: Any) -> TenantToken:
        calls.append({"url": url, "data": dict(data), "auth": auth})
        return TenantToken(_jwt(data.get("custom_claim")), time.time() + 3600)

    monkeypatch.setattr(_tenant_sql, "_oidc_token_request", fake)
    monkeypatch.setattr(_tenant_sql, "_caches", {})
    monkeypatch.setattr("databricks.sdk.config.Config", lambda: SimpleNamespace(
        host=HOST, client_id="sp-client-id", client_secret="sp-client-secret"))
    return calls


def test_builtin_provider_mints_client_credentials_with_the_claim(
    issued: list[str], oidc: list[dict[str, Any]], statements: list[dict[str, Any]],
) -> None:
    session = open_tenant_session(_builtin_cfg(), "acme", host=HOST)
    session.run("SELECT 1")
    assert oidc == [{
        "url": f"{HOST}/oidc/v1/token",
        "data": {"grant_type": "client_credentials", "scope": "sql", "custom_claim": "acme"},
        "auth": ("sp-client-id", "sp-client-secret"),
    }]
    assert statements[0]["token"] == _jwt("acme")


def test_builtin_provider_caches_per_tenant_and_refreshes_near_expiry(
    issued: list[str], oidc: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _builtin_cfg()
    open_tenant_session(cfg, "acme", host=HOST)
    open_tenant_session(cfg, "acme", host=HOST)  # cache hit
    open_tenant_session(cfg, "globex", host=HOST)
    assert [c["data"]["custom_claim"] for c in oidc] == ["acme", "globex"]

    def short_lived(url: str, data: dict[str, str], auth: Any) -> TenantToken:
        oidc.append({"url": url, "data": dict(data), "auth": auth})
        return TenantToken(_jwt(data.get("custom_claim")), time.time() + 30)  # < refresh_before_s

    monkeypatch.setattr(_tenant_sql, "_oidc_token_request", short_lived)
    monkeypatch.setattr(_tenant_sql, "_caches", {})
    open_tenant_session(cfg, "acme", host=HOST)
    open_tenant_session(cfg, "acme", host=HOST)  # inside the refresh window: minted again
    assert [c["data"]["custom_claim"] for c in oidc] == ["acme", "globex", "acme", "acme"]


def test_builtin_provider_token_exchange_mints_a_subject_then_exchanges(
    issued: list[str], oidc: list[dict[str, Any]],
) -> None:
    session = open_tenant_session(_builtin_cfg(claim_grant="token_exchange"), "acme", host=HOST)
    subject, exchange = oidc
    assert subject["data"] == {"grant_type": "client_credentials", "scope": "sql"}
    assert subject["auth"] == ("sp-client-id", "sp-client-secret")
    assert exchange["data"] == {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "client_id": "sp-client-id",
        "subject_token": _jwt(None),
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "scope": "sql",
        "custom_claim": "acme",
    }
    assert exchange["auth"] is None
    assert _tenant_sql._custom_claim_of(session.ws.config.token) == "acme"


@pytest.mark.parametrize("bad_token", [_jwt("globex"), "opaque-token"])
def test_token_with_a_foreign_or_unreadable_claim_is_refused(
    bad_token: str, issued: list[str], monkeypatch: pytest.MonkeyPatch, statements: list[dict[str, Any]],
) -> None:
    # An exchange keeps any claim the subject token already carried: the minted
    # token must carry exactly the requested claim, or nothing runs.
    monkeypatch.setattr(_tenant_sql, "_oidc_token_request",
                        lambda url, data, auth: TenantToken(bad_token, time.time() + 3600))
    monkeypatch.setattr(_tenant_sql, "_caches", {})
    monkeypatch.setattr("databricks.sdk.config.Config", lambda: SimpleNamespace(
        host=HOST, client_id="sp-client-id", client_secret="sp-client-secret"))
    with pytest.raises(TenantRefusedError, match="did not mint the requested custom claim"):
        open_tenant_session(_builtin_cfg(), "acme", host=HOST)
    assert statements == []


@pytest.mark.parametrize("claim", ["a\tb", "a\nb", "a\rb", "café", "☃", "", "   ", "x" * 1001])
def test_invalid_claim_refused_before_any_http(
    claim: str, issued: list[str], oidc: list[dict[str, Any]], statements: list[dict[str, Any]],
) -> None:
    with pytest.raises(TenantRefusedError, match="not a valid OAuth custom claim"):
        open_tenant_session(_builtin_cfg(), claim, host=HOST)
    assert oidc == [] and statements == []


@pytest.mark.parametrize("claim", ["acme corp (eu)!", "x" * 1000])
def test_printable_ascii_claim_mints(
    claim: str, issued: list[str], oidc: list[dict[str, Any]], statements: list[dict[str, Any]],
) -> None:
    open_tenant_session(_builtin_cfg(), claim, host=HOST)
    assert oidc[0]["data"]["custom_claim"] == claim


def test_builtin_provider_requires_sp_credentials(
    issued: list[str], monkeypatch: pytest.MonkeyPatch, statements: list[dict[str, Any]],
) -> None:
    monkeypatch.setattr("databricks.sdk.config.Config", lambda: SimpleNamespace(
        host=HOST, client_id="sp-client-id", client_secret=None))
    monkeypatch.setattr(_tenant_sql, "_caches", {})
    with pytest.raises(TenantRefusedError, match="OAuth credentials"):
        open_tenant_session(_builtin_cfg(), "acme", host=HOST)
    assert statements == []


def test_builtin_provider_never_logs_tokens_or_secrets(
    issued: list[str], oidc: list[dict[str, Any]], caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG, logger="apx_agent._tenant_sql"):
        open_tenant_session(_builtin_cfg(), "acme", host=HOST)
    assert "sp-client-secret" not in caplog.text
    assert _jwt("acme") not in caplog.text


def test_oidc_token_request_maps_the_response(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = SimpleNamespace(status_code=200, json=lambda: {"access_token": "tok", "expires_in": 600})
    monkeypatch.setattr("httpx.post", lambda *a, **k: resp)
    minted = _tenant_sql._oidc_token_request("https://workspace.example.com/oidc/v1/token", {"grant_type": "x"}, None)
    assert minted.token == "tok"
    assert minted.expires_at is not None and minted.expires_at > time.time() + 500


def test_oidc_token_request_errors_never_include_the_response_body(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = SimpleNamespace(status_code=400, json=lambda: {"error": "invalid_request", "detail": "would-be-secret"})
    monkeypatch.setattr("httpx.post", lambda *a, **k: resp)
    with pytest.raises(TenantRefusedError, match="HTTP 400") as info:
        _tenant_sql._oidc_token_request("https://workspace.example.com/oidc/v1/token", {"grant_type": "x"}, None)
    assert "would-be-secret" not in str(info.value)


def test_claim_grant_requires_the_builtin_provider() -> None:
    with pytest.raises(ValidationError, match="claim_grant"):
        _cfg(claim_grant="token_exchange")
    assert _builtin_cfg(claim_grant="token_exchange").claim_grant == "token_exchange"


def test_genie_tools_are_refused_in_tenant_mode() -> None:
    from apx_agent import genie_tool

    agent = LlmAgent(name="t", tools=[genie_tool("space-1")], tenant_sql=_cfg())
    with pytest.raises(ValueError, match="cannot use per-tenant credentials"):
        require_tenant_safe_tools(agent, _cfg())


# --- doctor -------------------------------------------------------------------


def test_doctor_flags_tools_refused_in_tenant_mode() -> None:
    from apx_agent._doctor import Status, check_tenant_sql
    from apx_agent._models import AgentConfig

    config = AgentConfig(name="t", tenant_sql=_cfg())
    assert check_tenant_sql(LlmAgent(name="t"), AgentConfig(name="t")) is None
    bad = check_tenant_sql(LlmAgent(name="t", tools=[_user_tool]), config)
    assert bad is not None and bad.status is Status.FAIL and "_user_tool" in bad.detail
    ok = check_tenant_sql(LlmAgent(name="t", tools=[sql_tool(tenant=True)]), config)
    assert ok is not None and ok.status is Status.OK and WAREHOUSE in ok.detail


# --- doctor: grants -----------------------------------------------------------

BASE = "main.raw.orders"
VIEW = "main.tenant.orders_v"
APP_SP = "app-sp-id"
TENANTS = "tenant-readers"


def _priv(name: str, inherited_from: str | None = None, kind: str = "SCHEMA") -> SimpleNamespace:
    return SimpleNamespace(
        privilege=SimpleNamespace(value=name),
        inherited_from_name=inherited_from,
        inherited_from_type=SimpleNamespace(value=kind) if inherited_from else None,
    )


def _grants_ws(effective: dict[Any, Any], acl: list[Any] | None = None,
               sp_id: str | None = APP_SP) -> MagicMock:
    """A workspace whose effective grants come from ``effective[(name, principal)]``.

    A value that is an exception is raised, as the SDK raises a permissions error."""
    ws = MagicMock()
    ws.apps.get.return_value = SimpleNamespace(service_principal_client_id=sp_id)

    def get_effective(securable: str, name: str, *, principal: str) -> SimpleNamespace:
        assert securable == "TABLE"
        value = effective[(name, principal)] if (name, principal) in effective else []
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(privilege_assignments=[SimpleNamespace(principal=principal, privileges=value)])

    ws.grants.get_effective.side_effect = get_effective
    ws.warehouses.get_permissions.return_value = SimpleNamespace(access_control_list=acl or [])
    return ws


def _acl(group: str, level: str) -> SimpleNamespace:
    return SimpleNamespace(user_name=None, group_name=group, service_principal_name=None,
                           all_permissions=[SimpleNamespace(permission_level=SimpleNamespace(value=level))])


def _grant_check(ws: MagicMock, **overrides: Any) -> Any:
    from apx_agent._doctor import _tenant_grant_check

    return _tenant_grant_check("t", _cfg(base_tables=[BASE], views=[VIEW], **overrides), ws)


@pytest.mark.parametrize(("who", "privileges", "fragment"), [
    (APP_SP, [_priv("SELECT")], "SELECT (granted on the table)"),
    (APP_SP, [_priv("ALL_PRIVILEGES")], "ALL_PRIVILEGES"),
    (APP_SP, [_priv("SELECT", "main.raw")], "SELECT (granted on schema main.raw)"),
    (TENANTS, [_priv("SELECT", "main", "CATALOG")], "granted on catalog main"),
])
def test_doctor_fails_on_base_table_read_grants(who: str, privileges: list[Any], fragment: str) -> None:
    from apx_agent._doctor import Status

    ws = _grants_ws({(BASE, who): privileges, (VIEW, TENANTS): [_priv("SELECT")]}, [_acl(TENANTS, "CAN_USE")])
    check = _grant_check(ws, tenant_principal=TENANTS)
    assert check.status is Status.FAIL
    assert f"{who} holds" in check.detail and BASE in check.detail and fragment in check.detail
    assert "bypasses row-level filtering" in check.detail


def test_doctor_passes_when_only_views_are_readable() -> None:
    from apx_agent._doctor import Status

    ws = _grants_ws({(BASE, APP_SP): [_priv("USE_SCHEMA", "main.raw")], (VIEW, TENANTS): [_priv("SELECT")]},
                    [_acl(TENANTS, "CAN_USE")])
    check = _grant_check(ws, tenant_principal=TENANTS)
    assert check.status is Status.OK, check.detail
    assert APP_SP in check.detail and TENANTS in check.detail
    # Both principals were inspected on the base table; only the tenant principal on the view.
    called = {(c.args[1], c.kwargs["principal"]) for c in ws.grants.get_effective.call_args_list}
    assert called == {(BASE, APP_SP), (BASE, TENANTS), (VIEW, TENANTS)}
    ws.warehouses.get_permissions.assert_called_once_with(WAREHOUSE)


def test_doctor_warns_when_tenant_principal_lacks_view_or_warehouse_access() -> None:
    from apx_agent._doctor import Status

    check = _grant_check(_grants_ws({}, [_acl("someone-else", "CAN_USE")]), tenant_principal=TENANTS)
    assert check.status is Status.WARN
    assert f"lacks SELECT on view {VIEW}" in check.detail
    assert f"no CAN USE on warehouse {WAREHOUSE}" in check.detail


def test_doctor_accepts_users_group_or_higher_warehouse_levels() -> None:
    from apx_agent._doctor import Status

    for acl in ([_acl("users", "CAN_USE")], [_acl(TENANTS, "CAN_MANAGE")]):
        ws = _grants_ws({(VIEW, TENANTS): [_priv("SELECT")]}, acl)
        assert _grant_check(ws, tenant_principal=TENANTS).status is Status.OK
    ws = _grants_ws({(VIEW, TENANTS): [_priv("SELECT")]}, [_acl(TENANTS, "CAN_VIEW")])
    assert _grant_check(ws, tenant_principal=TENANTS).status is Status.WARN


def test_doctor_without_tenant_principal_checks_only_the_app_sp() -> None:
    from apx_agent._doctor import Status

    ws = _grants_ws({})
    check = _grant_check(ws)
    assert check.status is Status.OK and APP_SP in check.detail
    ws.warehouses.get_permissions.assert_not_called()
    assert {c.args[1] for c in ws.grants.get_effective.call_args_list} == {BASE}


def test_doctor_permission_error_listing_grants_is_warn_not_fail() -> None:
    from databricks.sdk.errors import PermissionDenied

    from apx_agent._doctor import Status

    ws = _grants_ws({(BASE, APP_SP): PermissionDenied("no MANAGE")})
    ws.warehouses.get_permissions.side_effect = PermissionDenied("no warehouse ACL access")
    check = _grant_check(ws, tenant_principal=TENANTS)
    assert check.status is Status.WARN
    assert f"could not list grants on {BASE}, warehouse {WAREHOUSE} (grants unverified)" in check.detail
    assert check.fix is not None and "identity running it" in check.fix


def test_doctor_over_grant_still_fails_when_other_grants_are_unverified() -> None:
    from databricks.sdk.errors import PermissionDenied

    from apx_agent._doctor import Status

    ws = _grants_ws({(BASE, APP_SP): [_priv("SELECT")], (BASE, TENANTS): PermissionDenied("x")})
    assert _grant_check(ws, tenant_principal=TENANTS).status is Status.FAIL


def test_doctor_reports_missing_objects_and_undeployed_app() -> None:
    from databricks.sdk.errors import NotFound

    from apx_agent._doctor import Status

    check = _grant_check(_grants_ws({(BASE, APP_SP): NotFound("no table")}))
    assert check.status is Status.WARN and f"{BASE} not found" in check.detail
    skipped = _grant_check(_grants_ws({}, sp_id=None))
    assert skipped.status is Status.SKIP and "tenant_principal" in skipped.detail


def test_doctor_grant_check_is_skipped_offline_or_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import _defaults
    from apx_agent._doctor import Status, check_tenant_sql_grants
    from apx_agent._models import AgentConfig

    def no_client() -> None:
        raise AssertionError("no workspace call when offline or unconfigured")

    monkeypatch.setattr(_defaults, "_make_workspace_client", no_client)
    assert check_tenant_sql_grants(AgentConfig(name="t"), auth_ok=True, online=True) is None
    bare = check_tenant_sql_grants(AgentConfig(name="t", tenant_sql=_cfg()), auth_ok=True, online=True)
    assert bare is not None and bare.status is Status.SKIP and "base_tables" in bare.detail
    declared = AgentConfig(name="t", tenant_sql=_cfg(base_tables=[BASE]))
    offline = check_tenant_sql_grants(declared, auth_ok=True, online=False)
    assert offline is not None and offline.status is Status.SKIP and "--online" in offline.detail
    no_auth = check_tenant_sql_grants(declared, auth_ok=False, online=True)
    assert no_auth is not None and no_auth.status is Status.SKIP


def test_doctor_grant_check_runs_online(monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import _defaults
    from apx_agent._doctor import Status, check_tenant_sql_grants
    from apx_agent._models import AgentConfig

    ws = _grants_ws({(BASE, APP_SP): [_priv("SELECT")]})
    monkeypatch.setattr(_defaults, "_make_workspace_client", lambda: ws)
    config = AgentConfig(name="t", tenant_sql=_cfg(base_tables=[BASE]))
    check = check_tenant_sql_grants(config, auth_ok=True, online=True)
    assert check is not None and check.status is Status.FAIL
    ws.apps.get.assert_called_once_with("t")
