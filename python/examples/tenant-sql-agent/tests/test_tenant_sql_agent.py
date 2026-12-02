"""tenant-sql-agent — tenant isolation through the real tenant code path.

No Databricks access needed. The SQL executor and the workspace client built
from a tenant token are fakes injected at the same seams the repo's own
tenant tests use; everything between — tenant resolution, the token cache,
the example's provider, the pinned warehouse, the compiled tool — is the real
``apx_agent`` code.
"""
from __future__ import annotations

import importlib
import sys
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

import tokens as example_tokens
from apx_agent import Dependencies, LlmAgent, TenantRefusedError, TenantSqlConfig, sql_tool
from apx_agent import _tenant_sql
from apx_agent._obo import ApxIdentityError
from apx_agent._tenant_sql import open_tenant_session, require_tenant_safe_tools, resolve_tenant_id

HOST = "https://workspace.example.com"
ACME_TOKEN = "stand-in-token-acme"
GLOBEX_TOKEN = "stand-in-token-globex"

# What the fake warehouse returns per token — the rows Unity Catalog's row
# filter would keep for each tenant.
_ROWS_BY_TOKEN = {
    ACME_TOKEN: [{"order_id": "ORD-0001", "tenant_id": "acme", "item": "anvil"}],
    GLOBEX_TOKEN: [{"order_id": "ORD-0004", "tenant_id": "globex", "item": "lazy susan"}],
}


@pytest.fixture
def example_agent(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The example's agent module, with per-tenant tokens in the env."""
    monkeypatch.setenv("TENANT_SQL_TOKEN_ACME", ACME_TOKEN)
    monkeypatch.setenv("TENANT_SQL_TOKEN_GLOBEX", GLOBEX_TOKEN)
    sys.modules.pop("agent", None)
    module = importlib.import_module("agent")
    monkeypatch.setattr(_tenant_sql, "_caches", {})
    return module


@pytest.fixture
def cfg(example_agent: ModuleType) -> TenantSqlConfig:
    config = example_agent.agent.tenant_sql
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
    assert cfg.provider == "tokens:for_tenant"
    assert cfg.warehouse_id == example_agent.WAREHOUSE_ID
    assert cfg.trusted_callers == [example_agent.GATEWAY_CALLER]
    assert cfg.tenant_field == "tenant_id"
    assert cfg.tenant_header == "X-Tenant-Id"
    assert cfg.views == ["main.tenant_demo.orders_v"]
    assert cfg.base_tables == ["main.tenant_demo.orders"]
    # The example provider is importable and returns a real TenantToken.
    issued = example_tokens.for_tenant("acme")
    assert issued.token == ACME_TOKEN and issued.expires_at is not None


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


def test_provider_is_called_once_per_tenant(
    cfg: TenantSqlConfig, statements: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    real = example_tokens.for_tenant

    def counting(tenant_id: str) -> Any:
        calls.append(tenant_id)
        return real(tenant_id)

    monkeypatch.setattr(example_tokens, "for_tenant", counting)
    open_tenant_session(cfg, "acme", host=HOST)
    open_tenant_session(cfg, "acme", host=HOST)
    open_tenant_session(cfg, "globex", host=HOST)
    assert calls == ["acme", "globex"]  # the second acme session hit the cache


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


def test_unknown_tenant_refuses_without_leaking_the_id(
    cfg: TenantSqlConfig, statements: list[dict[str, Any]],
) -> None:
    with pytest.raises(TenantRefusedError, match="provider failed") as info:
        open_tenant_session(cfg, "initech", host=HOST)  # no TENANT_SQL_TOKEN_INITECH
    assert "initech" not in str(info.value)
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


def test_unsupported_tool_refused_at_startup(cfg: TenantSqlConfig) -> None:
    def reads_as_user(query: str, ws: Dependencies.UserClient) -> str:
        """Runs as the calling user — not allowed in tenant mode."""
        return query

    with pytest.raises(ValueError, match="cannot use per-tenant credentials"):
        require_tenant_safe_tools(LlmAgent(name="t", tools=[reads_as_user]), cfg)
