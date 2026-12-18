"""tenant-sql-agent — tenant isolation through the real identity code path.

No Databricks access needed. The OIDC token endpoint, the SQL executor, and
the workspace client built from a claim token are fakes injected at the same
seams the repo's own identity tests use; everything between — claim
resolution, claim validation, the token cache, the built-in custom-claim
provider, the pinned warehouse, the compiled tool — is the real ``apx_agent``
code.
"""
from __future__ import annotations

import base64
import importlib
import json
import sys
import time
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from apx_agent import (
    Dependencies,
    LlmAgent,
    QueryIdentityConfig,
    TenantRefusedError,
    TenantSqlConfig,
    TenantToken,
    sql_tool,
)
from apx_agent import _tenant_sql
from apx_agent._obo import ApxIdentityError
from apx_agent._tenant_sql import open_tenant_session, require_tenant_safe_tools, resolve_tenant_id, tenant_sql_for

HOST = "https://workspace.example.com"


def _jwt(claim: str | None) -> str:
    """An unsigned JWT-shaped token carrying ``custom.claim``, like the real endpoint's."""
    def seg(obj: Any) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    payload: dict[str, Any] = {"sub": "app-sp"}
    if claim is not None:
        payload["custom"] = {"claim": claim}
    return f"{seg({'alg': 'none'})}.{seg(payload)}.sig"


ACME_TOKEN = _jwt("acme")
GLOBEX_TOKEN = _jwt("globex")

# What the fake warehouse returns per token — the rows Unity Catalog's row
# filter would keep for each tenant's claim.
_ROWS_BY_TOKEN = {
    ACME_TOKEN: [{"order_id": "ORD-0001", "tenant_id": "acme", "item": "anvil"}],
    GLOBEX_TOKEN: [{"order_id": "ORD-0004", "tenant_id": "globex", "item": "lazy susan"}],
}


@pytest.fixture
def example_agent(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The example's agent module, with a fake OIDC endpoint behind the provider."""
    calls: list[dict[str, Any]] = []

    def fake_token_endpoint(url: str, data: dict[str, str], auth: Any) -> TenantToken:
        calls.append({"url": url, "data": dict(data), "auth": auth})
        return TenantToken(_jwt(data.get("custom_claim")), time.time() + 3600)

    monkeypatch.setattr(_tenant_sql, "_oidc_token_request", fake_token_endpoint)
    monkeypatch.setattr("databricks.sdk.config.Config", lambda: SimpleNamespace(
        host=HOST, client_id="sp-client-id", client_secret="sp-client-secret"))
    sys.modules.pop("agent", None)
    module = importlib.import_module("agent")
    monkeypatch.setattr(_tenant_sql, "_caches", {})
    module._oidc_calls = calls  # type: ignore[attr-defined]
    return module


@pytest.fixture
def cfg(example_agent: ModuleType) -> TenantSqlConfig:
    """The claim-path config the example's ``query_identity=`` derives."""
    config = tenant_sql_for(example_agent.agent)
    assert isinstance(config, TenantSqlConfig)
    return config


@pytest.fixture
def statements(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every statement run_sql would send, with the credential it ran as."""
    sent: list[dict[str, Any]] = []

    def fake_run_sql(ws: Any, sql: str, *, warehouse_id: str | None = None, warm_up: bool = True) -> list[dict[str, Any]]:
        sent.append({"token": ws.config.token, "sql": sql, "warehouse_id": warehouse_id, "warm_up": warm_up})
        return _ROWS_BY_TOKEN.get(ws.config.token, [])

    monkeypatch.setattr("apx_agent._sql.run_sql", fake_run_sql)
    monkeypatch.setattr("apx_agent._obo.make_obo_workspace_client", lambda obo: SimpleNamespace(
        config=SimpleNamespace(token=obo["user_token"], host=obo["workspace_host"])))
    return sent


# --- expected surface ---------------------------------------------------------


def test_example_exposes_expected_surface(example_agent: ModuleType, cfg: TenantSqlConfig) -> None:
    qi = example_agent.agent.query_identity
    assert isinstance(qi, QueryIdentityConfig)
    assert qi.warehouse_id == example_agent.WAREHOUSE_ID
    assert qi.trusted_callers == [example_agent.GATEWAY_CALLER]
    assert qi.claim_field == "tenant_id"
    assert qi.claim_header == "X-Tenant-Id"
    assert qi.views == ["main.tenant_demo.orders_v"]
    assert qi.base_tables == ["main.tenant_demo.orders"]
    # The claim path derives the built-in custom-claim provider config.
    assert cfg.provider == "apx:custom_claim"
    assert cfg.claim_grant == "client_credentials"


def test_example_agent_passes_the_startup_check(example_agent: ModuleType, cfg: TenantSqlConfig) -> None:
    require_tenant_safe_tools(example_agent.agent, cfg)  # no raise


# --- tenant isolation through the real code path ------------------------------


def test_two_tenants_get_different_rows(cfg: TenantSqlConfig, statements: list[dict[str, Any]]) -> None:
    acme = open_tenant_session(cfg, "acme", host=HOST)
    globex = open_tenant_session(cfg, "globex", host=HOST)
    acme_rows = acme.run("SELECT * FROM main.tenant_demo.orders_v")
    globex_rows = globex.run("SELECT * FROM main.tenant_demo.orders_v")
    assert {row["tenant_id"] for row in acme_rows} == {"acme"}
    assert {row["tenant_id"] for row in globex_rows} == {"globex"}
    assert [s["token"] for s in statements] == [ACME_TOKEN, GLOBEX_TOKEN]
    # Pinned warehouse, no warm-up: tenant mode never starts a stopped warehouse.
    assert statements[0]["warehouse_id"] == cfg.warehouse_id
    assert statements[0]["warm_up"] is False


def test_provider_mints_once_per_tenant_and_the_claim_is_the_tenant(
    cfg: TenantSqlConfig, example_agent: ModuleType, statements: list[dict[str, Any]],
) -> None:
    open_tenant_session(cfg, "acme", host=HOST)
    open_tenant_session(cfg, "acme", host=HOST)
    open_tenant_session(cfg, "globex", host=HOST)
    calls = example_agent._oidc_calls
    assert [c["data"]["custom_claim"] for c in calls] == ["acme", "globex"]  # cache hit on the second acme
    assert all(c["data"]["grant_type"] == "client_credentials" for c in calls)
    assert all(c["url"] == f"{HOST}/oidc/v1/token" for c in calls)


# --- trusted callers and refusals ----------------------------------------------


def test_tenant_resolution_trusts_only_the_configured_caller(cfg: TenantSqlConfig) -> None:
    caller = cfg.trusted_callers[0]
    assert resolve_tenant_id(cfg, callers=[caller], fields={"tenant_id": "acme"}) == "acme"
    assert resolve_tenant_id(cfg, callers=[caller], fields={}, header_value="acme") == "acme"


@pytest.mark.parametrize("callers", [[None, ""], ["some-intruder"]])
def test_untrusted_or_missing_caller_refuses(cfg: TenantSqlConfig, callers: list[str | None]) -> None:
    with pytest.raises(TenantRefusedError):
        resolve_tenant_id(cfg, callers=callers, fields={"tenant_id": "acme"})


@pytest.mark.parametrize("fields", [None, {}, {"tenant_id": None}, {"tenant_id": "acme'; DROP TABLE orders"}])
def test_missing_or_malformed_tenant_refuses(cfg: TenantSqlConfig, fields: Any) -> None:
    with pytest.raises(TenantRefusedError):
        resolve_tenant_id(cfg, callers=cfg.trusted_callers, fields=fields)


def test_invalid_claim_refused_before_any_http_or_sql(
    cfg: TenantSqlConfig, example_agent: ModuleType, statements: list[dict[str, Any]],
) -> None:
    with pytest.raises(TenantRefusedError, match="not a valid OAuth custom claim"):
        open_tenant_session(cfg, "acme\tcorp", host=HOST)
    assert example_agent._oidc_calls == []
    assert statements == []


# --- no fallback, ever ----------------------------------------------------------


def test_no_service_principal_fallback(cfg: TenantSqlConfig, statements: list[dict[str, Any]],
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent._compile import CompileContext, _make_langchain_tool

    monkeypatch.setenv("DATABRICKS_APP_NAME", "app")
    monkeypatch.setenv("APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK", "true")
    user_ws, service_ws = MagicMock(name="user_ws"), MagicMock(name="service_ws")
    ctx = CompileContext(service_ws=service_ws, user_ws=user_ws, model="m", tenant_mode=True, tenant=None)
    tool = _make_langchain_tool(sql_tool(tenant=True), ctx)
    with pytest.raises(ApxIdentityError, match="requires a resolved tenant"):
        tool.invoke({"query": "SELECT 1"})
    assert statements == []
    user_ws.statement_execution.execute_statement.assert_not_called()
    service_ws.statement_execution.execute_statement.assert_not_called()


def test_no_claim_runs_as_the_caller_on_the_pinned_warehouse(
    cfg: TenantSqlConfig, statements: list[dict[str, Any]],
) -> None:
    """query_identity= (#1448): a request naming no tenant runs as the caller."""
    from apx_agent._compile import CompileContext, _make_langchain_tool

    user_ws = SimpleNamespace(config=SimpleNamespace(token="user-token", host=HOST))
    ctx = CompileContext(service_ws=None, user_ws=user_ws, model="m", tenant_mode=True,
                         tenant_fallback_warehouse=cfg.warehouse_id)
    tool = _make_langchain_tool(sql_tool(tenant=True), ctx)
    tool.invoke({"query": "SELECT 1"})
    assert statements == [{"token": "user-token", "sql": "SELECT 1",
                           "warehouse_id": cfg.warehouse_id, "warm_up": False}]


def test_unsupported_tool_refused_at_startup(cfg: TenantSqlConfig) -> None:
    def reads_as_user(query: str, ws: Dependencies.UserClient) -> str:
        """Runs as the calling user — not allowed in tenant mode."""
        return query

    with pytest.raises(ValueError, match="cannot use per-tenant credentials"):
        require_tenant_safe_tools(LlmAgent(name="t", tools=[reads_as_user]), cfg)
