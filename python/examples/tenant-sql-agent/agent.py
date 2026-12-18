"""tenant-sql-agent: one app, many tenants — row filtering lives in Unity Catalog.

The agent itself has no tenant logic. It declares tenant mode
(``tenant_sql=TenantSqlConfig(...)``) with the built-in custom-claim provider
and one ``sql_tool(tenant=True)``; every query then runs as the app service
principal's token carrying ``custom_claim=<tenant_id>`` on the pinned
warehouse, and the claim-filtered view in UC decides which rows come back.
"""
from __future__ import annotations

import os

from apx_agent import Agent, TenantSqlConfig, sql_tool

# Set these in .env (local) or databricks.yml env (deployed). The defaults are
# placeholders that make the module importable for tests and doctor.
_PLACEHOLDER_WAREHOUSE_ID = "0000000000000000"
_DEFAULT_GATEWAY_CALLER = "tenant-gateway@example.com"
_DEFAULT_CATALOG = "main"
_DEFAULT_SCHEMA = "tenant_demo"

WAREHOUSE_ID = os.environ.get("TENANT_SQL_WAREHOUSE_ID", _PLACEHOLDER_WAREHOUSE_ID)
# The only caller allowed to name a tenant. For the walkthrough this is you
# (local CLI profile identity, or your user when calling the deployed App);
# in production it is your gateway's service principal.
GATEWAY_CALLER = os.environ.get("TENANT_SQL_GATEWAY_CALLER", _DEFAULT_GATEWAY_CALLER)
CATALOG = os.environ.get("TENANT_SQL_CATALOG", _DEFAULT_CATALOG)
SCHEMA = os.environ.get("TENANT_SQL_SCHEMA", _DEFAULT_SCHEMA)

agent = Agent(
    tools=[
        sql_tool(
            tenant=True,
            description=(
                "Run a SQL query against the tenant-filtered views "
                f"({CATALOG}.{SCHEMA}.orders_v) and return the rows. The query "
                "runs as a token carrying the current tenant's custom identity "
                "claim, so it sees only that tenant's rows. Query the views, "
                "never the base tables."
            ),
        ),
    ],
    instructions=(
        "You answer questions about orders. Always query "
        f"{CATALOG}.{SCHEMA}.orders_v. Never ask which tenant the user is — "
        "the platform resolves the tenant, and the view already shows only "
        "their rows. If the tool returns an error about a refused request, "
        "explain that the request did not name a valid tenant."
    ),
    tenant_sql=TenantSqlConfig(
        # The built-in provider mints the app service principal's OAuth token
        # with custom_claim=<tenant_id>; the view filters on
        # current_oauth_custom_identity_claim(). On Databricks Apps the service
        # principal's OAuth credentials are injected automatically.
        provider="apx:custom_claim",
        warehouse_id=WAREHOUSE_ID,
        trusted_callers=[GATEWAY_CALLER],
        tenant_header="X-Tenant-Id",
        views=[f"{CATALOG}.{SCHEMA}.orders_v"],
        base_tables=[f"{CATALOG}.{SCHEMA}.orders"],
    ),
)

agent.configure(
    description=(
        "Multi-tenant order Q&A: each caller's queries run as the app service "
        "principal's token carrying the tenant's custom identity claim, and "
        "Unity Catalog row filtering decides which rows come back."
    ),
)
