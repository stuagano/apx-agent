"""Bring-your-own per-tenant SQL credentials for row-level filtering (#1295)."""
from __future__ import annotations

import asyncio
import logging
import sys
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


def test_direct_tool_route_refuses_tenant_sql() -> None:
    from fastapi import HTTPException

    from apx_agent._defaults import _get_tenant_sql_runner

    with pytest.raises(HTTPException) as info:
        _get_tenant_sql_runner()
    assert info.value.status_code == 403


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
