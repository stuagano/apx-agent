"""One identity setting — per-request query identity resolution (#1448).

``query_identity=`` resolves, per request: a claim named by a trusted caller
→ the app service principal with that OAuth custom identity claim; a
forwarded caller → that caller; neither → the app service principal. The
deprecated ``tenant_sql=`` keeps its strict every-request-needs-a-tenant
behavior (covered in test_tenant_sql.py).
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from apx_agent import Dependencies, LlmAgent, QueryIdentityConfig, TenantRefusedError, TenantSqlConfig, sql_tool
from apx_agent import _tenant_sql
from apx_agent._tenant_sql import (
    TenantToken,
    open_tenant_session,
    require_tenant_safe_tools,
    resolve_optional_tenant_id,
    tenant_principal,
)
from tests.test_runtime_targets import ToolModel

HOST = "https://workspace.example.com"
WAREHOUSE = "wh-pinned"


def _qi(**overrides: Any) -> QueryIdentityConfig:
    base: dict[str, Any] = {"warehouse_id": WAREHOUSE, "trusted_callers": ["gateway-sp"]}
    return QueryIdentityConfig(**{**base, **overrides})


def _agent(*tools: Any, **qi: Any) -> Any:
    return LlmAgent(name="tenants", tools=list(tools), query_identity=_qi(**qi))


@pytest.fixture
def issued(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The built-in claim minter, stubbed: records each tenant, never touches HTTP."""
    calls: list[str] = []

    def mint(tenant_id: str, *, grant: str) -> TenantToken:
        calls.append(tenant_id)
        return TenantToken(f"token-{tenant_id}", expires_at=time.time() + 600)

    monkeypatch.setattr(_tenant_sql, "_mint_custom_claim_token", mint)
    monkeypatch.setattr(_tenant_sql, "_caches", {})
    # The PAT-only client the claim token builds; no network in unit tests.
    monkeypatch.setattr("apx_agent._obo.make_obo_workspace_client", lambda obo: SimpleNamespace(
        config=SimpleNamespace(token=obo["user_token"], host=obo["workspace_host"])))
    return calls


@pytest.fixture
def tool_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deterministic model; the real graph must dispatch the requested tool."""
    monkeypatch.setattr("apx_agent._compile._build_chat_databricks", lambda *a, **k: ToolModel())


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


# --- model and settings -------------------------------------------------------


@pytest.mark.parametrize("bad", [
    {"claim_pattern": "("},
    {"views": ["main.tenant_view"]},
    {"base_tables": ["main..orders"]},
    {"views": ["main.s.orders"], "base_tables": ["main.s.orders"]},
    {"unknown_key": 1},
])
def test_config_rejects_bad_claim_settings(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _qi(**bad)


def test_claim_path_requires_a_warehouse() -> None:
    with pytest.raises(ValidationError, match="warehouse_id"):
        QueryIdentityConfig(trusted_callers=["gw"])


def test_agent_setting_derives_the_claim_path() -> None:
    from apx_agent._settings import resolve_settings

    agent = _agent(sql_tool(tenant=True), claim_header="X-Tenant", views=["c.s.v"], base_tables=["c.s.t"])
    config = resolve_settings(agent, None)
    assert config.query_identity is not None
    derived = config.tenant_sql
    assert isinstance(derived, TenantSqlConfig)
    assert derived.provider == "apx:custom_claim"
    assert (derived.warehouse_id, derived.trusted_callers) == (WAREHOUSE, ["gateway-sp"])
    assert (derived.tenant_field, derived.tenant_header) == ("tenant_id", "X-Tenant")
    assert (derived.views, derived.base_tables) == (["c.s.v"], ["c.s.t"])


def test_agent_setting_and_toml_block_validate() -> None:
    from apx_agent._models import AgentConfig

    agent = LlmAgent(name="t", tools=[sql_tool(tenant=True)],
                     query_identity={"warehouse_id": WAREHOUSE, "trusted_callers": ["gw"]})  # type: ignore[arg-type]
    assert isinstance(agent.query_identity, QueryIdentityConfig)
    config = AgentConfig.model_validate({"name": "t", "query_identity": {
        "warehouse_id": WAREHOUSE, "trusted_callers": ["gw"]}})
    assert config.tenant_sql is not None and config.tenant_sql.provider == "apx:custom_claim"


def test_declaring_both_identity_settings_fails() -> None:
    cfg = TenantSqlConfig(provider="m:f", warehouse_id=WAREHOUSE, trusted_callers=["gw"])
    with pytest.raises(ValueError, match="declare identity once"):
        LlmAgent(name="t", tools=[], tenant_sql=cfg, query_identity=_qi())
    from apx_agent._models import AgentConfig

    with pytest.raises(ValidationError, match="declare identity once"):
        AgentConfig.model_validate({"name": "t", "tenant_sql": cfg.model_dump(),
                                    "query_identity": _qi().model_dump()})


def test_tenant_sql_deprecation_warning_points_at_query_identity() -> None:
    from apx_agent._settings import resolve_settings

    legacy = LlmAgent(name="t", tools=[], tenant_sql=TenantSqlConfig(
        provider="m:f", warehouse_id=WAREHOUSE, trusted_callers=["gw"]))
    with pytest.warns(FutureWarning, match="query_identity"):
        resolve_settings(legacy, None)
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error", FutureWarning)
        resolve_settings(_agent(sql_tool(tenant=True)), None)


def test_cross_source_identity_conflict() -> None:
    from apx_agent._models import AgentConfig
    from apx_agent._settings import SettingsConflict, resolve_settings

    toml = AgentConfig.model_validate({"name": "t", "query_identity": _qi().model_dump()})
    legacy = LlmAgent(name="t", tools=[], tenant_sql=TenantSqlConfig(
        provider="m:f", warehouse_id=WAREHOUSE, trusted_callers=["gw"]))
    with pytest.raises(SettingsConflict, match="declare identity once"):
        resolve_settings(legacy, toml)


def test_no_trusted_callers_means_no_claim_path() -> None:
    from apx_agent._settings import resolve_settings

    agent = LlmAgent(name="t", tools=[], query_identity=QueryIdentityConfig())
    config = resolve_settings(agent, None)
    assert config.query_identity is not None and config.tenant_sql is None


# --- optional (lenient) resolution --------------------------------------------


def test_optional_resolution_returns_none_when_no_claim_is_named() -> None:
    cfg = _qi()._as_tenant_sql()
    assert resolve_optional_tenant_id(cfg, callers=["gateway-sp"], fields=None) is None
    assert resolve_optional_tenant_id(cfg, callers=[None], fields={"other": 1}) is None


def test_optional_resolution_applies_the_full_rules_to_a_named_claim() -> None:
    cfg = _qi()._as_tenant_sql()
    assert resolve_optional_tenant_id(cfg, callers=["gateway-sp"], fields={"tenant_id": "acme"}) == "acme"
    with pytest.raises(TenantRefusedError, match="trusted_callers"):
        resolve_optional_tenant_id(cfg, callers=["someone-else"], fields={"tenant_id": "acme"})
    with pytest.raises(TenantRefusedError, match="authenticated upstream caller"):
        resolve_optional_tenant_id(cfg, callers=[None], fields={"tenant_id": "acme"})
    with pytest.raises(TenantRefusedError, match="tenant_pattern"):
        resolve_optional_tenant_id(cfg, callers=["gateway-sp"], fields={"tenant_id": "bad tenant"})


# --- compile-time resolution ---------------------------------------------------


def record(value: str, sql: Dependencies.TenantSql) -> str:
    """Record a value through the resolved query identity."""
    sql(f"SELECT '{value}'")
    return value


def whoami(principal: Dependencies.Principal) -> str | None:
    """Return the memory principal."""
    return principal


def _graph(agent: Any, *, user_ws: Any = None, service_ws: Any = None, headers: Any = None) -> Any:
    from apx_agent import compile_to_langgraph

    return compile_to_langgraph(agent, ws=user_ws, service_ws=service_ws, model="m", headers=headers)


def test_no_claim_runs_as_the_user_on_the_pinned_warehouse(
    tool_model: None, issued: list[str], statements: list[dict[str, Any]],
) -> None:
    user_ws = SimpleNamespace(config=SimpleNamespace(token="user-token", host=HOST))
    graph = _graph(_agent(record), user_ws=user_ws)
    graph.invoke({"messages": [("human", "record x")]})
    assert statements == [{"token": "user-token", "host": HOST, "sql": "SELECT 'proof'",
                           "warehouse_id": WAREHOUSE, "warm_up": False}]
    assert issued == []


def test_no_claim_and_no_user_runs_as_the_app_service_principal(
    tool_model: None, issued: list[str], statements: list[dict[str, Any]],
) -> None:
    service_ws = SimpleNamespace(config=SimpleNamespace(token="sp-token", host=HOST))
    graph = _graph(_agent(record), service_ws=service_ws)
    graph.invoke({"messages": [("human", "record x")]})
    assert [s["token"] for s in statements] == ["sp-token"]
    assert statements[0]["warehouse_id"] == WAREHOUSE
    assert issued == []


def test_a_resolved_claim_runs_as_the_claim_token(
    tool_model: None, issued: list[str], statements: list[dict[str, Any]],
) -> None:
    from apx_agent import compile_to_langgraph

    agent = _agent(record)
    session = open_tenant_session(agent.query_identity._as_tenant_sql(), "acme", host=HOST)
    graph = compile_to_langgraph(agent, ws=None, service_ws=None, model="m", tenant=session)
    graph.invoke({"messages": [("human", "record x")]})
    assert [s["token"] for s in statements] == ["token-acme"]
    assert issued == ["acme"]


def test_principal_is_tenant_scoped_only_when_a_claim_resolved(issued: list[str]) -> None:
    from apx_agent._compile import CompileContext, _resolve_deps_for_fn

    cfg = _qi()._as_tenant_sql()
    headers = SimpleNamespace(user_id="gateway-sp")
    session = open_tenant_session(cfg, "acme", host=HOST)
    claimed = CompileContext(service_ws=None, user_ws=None, model="m", headers=headers,
                             tenant_mode=True, tenant=session, tenant_fallback_warehouse=WAREHOUSE)
    assert _resolve_deps_for_fn(whoami, claimed) == {"principal": tenant_principal("gateway-sp", "acme")}
    unclaimed = CompileContext(service_ws=None, user_ws=None, model="m", headers=headers,
                               tenant_mode=True, tenant_fallback_warehouse=WAREHOUSE)
    assert _resolve_deps_for_fn(whoami, unclaimed) == {"principal": "gateway-sp"}


def test_tools_that_cannot_honor_a_claim_fail_at_compile() -> None:
    def uses_user_client(query: str, ws: Dependencies.UserClient) -> str:
        """Uses the per-user client."""
        return query

    agent = _agent(record, uses_user_client)
    with pytest.raises(ValueError, match="refused under the custom-claim path"):
        require_tenant_safe_tools(agent, agent.query_identity._as_tenant_sql())
    with pytest.raises(ValueError, match="refused under the custom-claim path"):
        _graph(agent, user_ws=MagicMock(), service_ws=MagicMock())


def test_genie_tools_are_refused_under_the_claim_path() -> None:
    from apx_agent import genie_tool

    agent = _agent(genie_tool("space-1"))
    with pytest.raises(ValueError, match="refused under the custom-claim path"):
        require_tenant_safe_tools(agent, agent.query_identity._as_tenant_sql())


def test_lenient_without_any_client_still_refuses(statements: list[dict[str, Any]]) -> None:
    from apx_agent._compile import CompileContext, _make_langchain_tool
    from apx_agent._obo import ApxIdentityError

    ctx = CompileContext(service_ws=None, user_ws=None, model="m", tenant_mode=True,
                         tenant_fallback_warehouse=WAREHOUSE)
    tool = _make_langchain_tool(sql_tool(tenant=True), ctx)
    with pytest.raises(ApxIdentityError, match="requires a resolved tenant"):
        tool.invoke({"query": "SELECT 1"})
    assert statements == []


# --- ChatAgent flow ------------------------------------------------------------


@pytest.fixture
def chat(monkeypatch: pytest.MonkeyPatch, issued: list[str], statements: list[dict[str, Any]]) -> Any:
    from langgraph.checkpoint.memory import InMemorySaver

    from apx_agent import _chat_agent
    from apx_agent._defaults import DatabricksAppsHeaders

    monkeypatch.setattr("apx_agent._compile._build_chat_databricks", lambda *a, **k: ToolModel())
    service_ws = SimpleNamespace(config=SimpleNamespace(token="sp-token", host=HOST))
    user_ws = SimpleNamespace(config=SimpleNamespace(token="user-token", host=HOST))

    def auth(custom_inputs: dict[str, Any] | None) -> Any:
        user_id = (custom_inputs or {}).get("user_id")
        headers = DatabricksAppsHeaders(host=None, user_name=None, user_id=user_id,
                                        user_email=None, request_id=None, token=None)
        return _chat_agent._WsAndHeaders(user_ws=user_ws, service_ws=service_ws, headers=headers)

    monkeypatch.setattr(_chat_agent, "_resolve_ws_and_headers", auth)
    saver = InMemorySaver()

    def build(*tools: Any) -> Any:
        return _chat_agent.chat_agent_for(_agent(*(tools or (record,))), model="test", checkpointer=saver)

    return SimpleNamespace(build=build, saver=saver, user_ws=user_ws, service_ws=service_ws)


GATEWAY = {"X-Forwarded-User": "gw-1", "X-Forwarded-Email": "gateway-sp"}


def _turn(chat_agent: Any, custom_inputs: dict[str, Any] | None, headers: dict[str, str] = GATEWAY) -> Any:
    from mlflow.types.agent import ChatAgentMessage

    from apx_agent._tenant_sql import trusted_request_headers

    with trusted_request_headers(headers):
        return chat_agent.predict([ChatAgentMessage(role="user", content="record")], custom_inputs=custom_inputs)


def test_chat_no_claim_runs_as_the_user(chat: Any, statements: list[dict[str, Any]], issued: list[str]) -> None:
    _turn(chat.build(), {"session_id": "s", "user_id": "alice"})
    assert [s["token"] for s in statements] == ["user-token"]
    assert statements[0]["warehouse_id"] == WAREHOUSE
    assert issued == []


def test_chat_claim_from_a_trusted_caller_runs_as_the_claim(
    chat: Any, statements: list[dict[str, Any]], issued: list[str],
) -> None:
    _turn(chat.build(), {"tenant_id": "acme", "session_id": "s", "user_id": "gw-1"})
    assert [s["token"] for s in statements] == ["token-acme"]
    assert issued == ["acme"]


def test_chat_claim_from_an_untrusted_caller_is_refused(
    chat: Any, statements: list[dict[str, Any]], issued: list[str],
) -> None:
    with pytest.raises(TenantRefusedError, match="trusted_callers"):
        _turn(chat.build(), {"tenant_id": "acme", "session_id": "s", "user_id": "x"},
              {"X-Forwarded-Email": "someone-else"})
    assert statements == [] and issued == []


# --- durable agent server -------------------------------------------------------


MESSAGES = [{"role": "user", "content": "record"}]


@pytest.fixture
def durable(monkeypatch: pytest.MonkeyPatch, issued: list[str], statements: list[dict[str, Any]]) -> Any:
    from databricks_agentkit.runtime.auth import RequestAuthContext
    from langgraph.checkpoint.memory import InMemorySaver

    from apx_agent._durable_agent import compile_durable_handlers

    monkeypatch.setattr("apx_agent._compile._build_chat_databricks", lambda *a, **k: ToolModel())
    service_ws = SimpleNamespace(config=SimpleNamespace(token="sp-token", host=HOST))
    caller = SimpleNamespace(
        config=SimpleNamespace(token="caller-token", host=HOST),
        current_user=SimpleNamespace(me=lambda: SimpleNamespace(id="42", user_name="gateway-sp")),
    )
    monkeypatch.setattr(RequestAuthContext, "client_for", lambda self, mode: caller)
    agent = _agent(record)
    handlers = compile_durable_handlers(agent, model="test", service_ws=service_ws, checkpointer=InMemorySaver())

    def invoke(value: Any, *, session: str = "same", auth: Any = "default") -> Any:
        request_auth = RequestAuthContext(token=None, principal="42", local=True) if auth == "default" else auth
        context = SimpleNamespace(request_auth=request_auth, session_id=session,
                                  is_recovery=False, invocation_id="inv")

        async def run() -> Any:
            return await handlers.invoke(value, context)

        return asyncio.run(run())

    return SimpleNamespace(invoke=invoke, caller=caller, handlers=handlers, service_ws=service_ws)


def test_durable_no_claim_runs_as_the_caller(durable: Any, statements: list[dict[str, Any]], issued: list[str]) -> None:
    result = durable.invoke({"messages": MESSAGES})
    assert result["status"] == "completed"
    assert [s["token"] for s in statements] == ["caller-token"]
    assert statements[0]["warehouse_id"] == WAREHOUSE
    assert issued == []


def test_durable_claim_runs_as_the_claim(durable: Any, statements: list[dict[str, Any]], issued: list[str]) -> None:
    result = durable.invoke({"messages": MESSAGES, "tenant_id": "acme"})
    assert result["status"] == "completed"
    assert [s["token"] for s in statements] == ["token-acme"]
    assert issued == ["acme"]


def test_durable_anonymous_runs_as_the_service_principal(
    durable: Any, statements: list[dict[str, Any]], issued: list[str],
) -> None:
    result = durable.invoke({"messages": MESSAGES}, auth=None)
    assert result["status"] == "completed"
    assert [s["token"] for s in statements] == ["sp-token"]
    assert issued == []


def test_durable_anonymous_claim_is_refused(durable: Any, statements: list[dict[str, Any]], issued: list[str]) -> None:
    with pytest.raises(TenantRefusedError, match="authenticated upstream caller"):
        durable.invoke({"messages": MESSAGES, "tenant_id": "acme"}, auth=None)
    assert statements == [] and issued == []


def test_durable_untrusted_claim_is_refused(durable: Any, statements: list[dict[str, Any]], issued: list[str]) -> None:
    durable.caller.current_user = SimpleNamespace(me=lambda: SimpleNamespace(id="7", user_name="someone-else"))
    with pytest.raises(TenantRefusedError, match="trusted_callers"):
        durable.invoke({"messages": MESSAGES, "tenant_id": "acme"})
    assert statements == [] and issued == []


def test_durable_history_reads_the_callers_own_thread(durable: Any) -> None:
    durable.invoke({"messages": MESSAGES})
    transcript = durable.handlers.history("same", None)
    assert "messages" in transcript  # query_identity= does not refuse history reads


def test_durable_claim_scopes_threads_per_tenant(durable: Any) -> None:
    acme = durable.invoke({"messages": MESSAGES, "tenant_id": "acme"})
    globex = durable.invoke({"messages": MESSAGES, "tenant_id": "globex"})
    plain = durable.invoke({"messages": MESSAGES})
    assert acme["checkpoint"]["thread_id"] != globex["checkpoint"]["thread_id"]
    assert acme["checkpoint"]["thread_id"] != plain["checkpoint"]["thread_id"]


# --- responses agent -------------------------------------------------------------


def test_responses_optional_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent import _responses_agent

    agent = _agent(sql_tool(tenant=True), claim_header="X-Tenant")
    monkeypatch.setattr(_responses_agent, "_request_headers", lambda: {})
    assert _responses_agent._request_tenant_id(agent, {"other": 1}) is None
    with pytest.raises(TenantRefusedError, match="authenticated upstream caller"):
        _responses_agent._request_tenant_id(agent, {"tenant_id": "acme"})
    monkeypatch.setattr(_responses_agent, "_request_headers",
                        lambda: {"X-Forwarded-Email": "gateway-sp", "X-Tenant": "acme"})
    assert _responses_agent._request_tenant_id(agent, {}) == "acme"


# --- direct /tools/<name> routes and MCP dispatch --------------------------------


async def _served_tools(*tools: Any, **qi: Any) -> Any:
    from fastapi import FastAPI

    from apx_agent import AgentConfig, setup_agent

    app = FastAPI()
    app.state.workspace_client = SimpleNamespace(config=SimpleNamespace(token="sp-token", host=HOST))
    agent = _agent(*tools, **qi)
    ctx = await setup_agent(app, agent, AgentConfig(name="tenants", api_prefix="/api"))
    return SimpleNamespace(app=app, ctx=ctx)


async def _post_tool(app: Any, name: str, body: dict[str, Any], headers: dict[str, str]) -> Any:
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://internal") as client:
        return await client.post(f"/api/tools/{name}", json=body, headers=headers)


@pytest.fixture
async def tools_app(issued: list[str], statements: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr("apx_agent._defaults._make_workspace_client", lambda token=None, host=None: SimpleNamespace(
        config=SimpleNamespace(token=token, host=HOST)))
    return await _served_tools(record, whoami, claim_header="X-Tenant")


@pytest.mark.asyncio
async def test_tool_route_no_claim_runs_as_the_forwarded_caller(
    tools_app: Any, statements: list[dict[str, Any]], issued: list[str],
) -> None:
    resp = await _post_tool(tools_app.app, "record", {"value": "x"},
                            {**GATEWAY, "X-Forwarded-Access-Token": "user-token"})
    assert resp.status_code == 200, resp.text
    assert statements == [{"token": "user-token", "host": HOST, "sql": "SELECT 'x'",
                           "warehouse_id": WAREHOUSE, "warm_up": False}]
    assert issued == []


@pytest.mark.asyncio
async def test_tool_route_no_claim_and_no_token_runs_as_the_app_sp(
    tools_app: Any, statements: list[dict[str, Any]], issued: list[str],
) -> None:
    resp = await _post_tool(tools_app.app, "record", {"value": "x"}, GATEWAY)
    assert resp.status_code == 200, resp.text
    assert [s["token"] for s in statements] == ["sp-token"]
    assert issued == []


@pytest.mark.asyncio
async def test_tool_route_claim_runs_as_the_claim(
    tools_app: Any, statements: list[dict[str, Any]], issued: list[str],
) -> None:
    resp = await _post_tool(tools_app.app, "record", {"value": "x"}, {**GATEWAY, "X-Tenant": "acme"})
    assert resp.status_code == 200, resp.text
    assert [s["token"] for s in statements] == ["token-acme"]
    assert issued == ["acme"]


@pytest.mark.asyncio
async def test_tool_route_untrusted_claim_is_refused(
    tools_app: Any, statements: list[dict[str, Any]], issued: list[str],
) -> None:
    resp = await _post_tool(tools_app.app, "record", {"value": "x"},
                            {"X-Forwarded-Email": "someone-else", "X-Tenant": "acme"})
    assert resp.status_code == 403 and "trusted_callers" in resp.text
    assert statements == [] and issued == []


@pytest.mark.asyncio
async def test_tool_route_principal_follows_the_resolution(tools_app: Any) -> None:
    plain = await _post_tool(tools_app.app, "whoami", {}, GATEWAY)
    claimed = await _post_tool(tools_app.app, "whoami", {}, {**GATEWAY, "X-Tenant": "acme"})
    assert plain.json() == "gw-1"
    assert claimed.json() == tenant_principal("gw-1", "acme")


@pytest.mark.asyncio
async def test_mcp_dispatch_works_without_a_claim(tools_app: Any, statements: list[dict[str, Any]]) -> None:
    from mcp.types import CallToolRequest, CallToolRequestParams

    from apx_agent._mcp import _build_mcp_components, mcp_tenant_headers, set_mcp_auth

    server = _build_mcp_components(tools_app.ctx, tools_app.app, "/api").server

    async def call(tenant_headers: dict[str, str] | None) -> str:
        set_mcp_auth("", "", "gateway-sp", tenant_headers)
        request = CallToolRequest(method="tools/call",
                                  params=CallToolRequestParams(name="record", arguments={"value": "m"}))
        return (await server.request_handlers[CallToolRequest](request)).root.content[0].text

    assert "403" not in await call(None)
    assert "403" not in await call({"X-Forwarded-User": "gw-1", "X-Tenant": "acme"})
    assert [s["token"] for s in statements] == ["sp-token", "token-acme"]

    inbound = SimpleNamespace(app=tools_app.app, headers={**GATEWAY, "X-Tenant": "acme", "Other": "x"})
    assert mcp_tenant_headers(inbound) == {"X-Forwarded-User": "gw-1", "X-Tenant": "acme"}


# --- doctor -----------------------------------------------------------------------


def test_doctor_reports_the_claim_path() -> None:
    from apx_agent._doctor import Status, check_query_identity
    from apx_agent._models import AgentConfig

    config = AgentConfig.model_validate({"name": "t", "query_identity": _qi(claim_header="X-Tenant").model_dump()})
    check = check_query_identity(config)
    assert check is not None and check.status is Status.OK
    assert "custom identity claim" in check.detail and "gateway" not in check.detail
    assert check_query_identity(AgentConfig(name="t")) is None


def test_doctor_flags_a_claim_path_with_no_trusted_callers() -> None:
    from apx_agent._doctor import Status, check_query_identity
    from apx_agent._models import AgentConfig

    config = AgentConfig.model_validate({"name": "t", "query_identity": {"warehouse_id": WAREHOUSE}})
    check = check_query_identity(config)
    assert check is not None and check.status is Status.FAIL
    assert "trusted_callers is empty" in check.detail
    empty = check_query_identity(AgentConfig.model_validate({"name": "t", "query_identity": {}}))
    assert empty is not None and empty.status is Status.OK
    assert "no claim path" in empty.detail


def test_doctor_tools_check_fires_for_the_claim_path() -> None:
    from apx_agent._doctor import Status, check_tenant_sql
    from apx_agent._settings import resolve_settings

    def uses_user_client(query: str, ws: Dependencies.UserClient) -> str:
        """Uses the per-user client."""
        return query

    agent = _agent(record, uses_user_client)
    config = resolve_settings(agent, None)
    check = check_tenant_sql(agent, config)
    assert check is not None and check.status is Status.FAIL
    assert "cannot use per-tenant credentials" in check.detail
