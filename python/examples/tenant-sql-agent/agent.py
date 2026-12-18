"""tenant-sql-agent: one app, many tenants — row filtering lives in Unity Catalog.

The agent itself has no tenant logic. It declares one identity setting
(``query_identity=QueryIdentityConfig(...)``) and one ``sql_tool(tenant=True)``.
A trusted caller naming a tenant runs queries as the app service principal's
token carrying ``custom_claim=<tenant_id>`` on the pinned warehouse, and the
claim-filtered view in UC decides which rows come back. A request naming no
tenant runs as the calling user or the app service principal.
"""
from __future__ import annotations

import os

from apx_agent import Agent, QueryIdentityConfig, sql_tool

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
                f"({CATALOG}.{SCHEMA}.orders_v) and return the rows. When the "
                "request names a tenant, the query runs as a token carrying "
                "that tenant's custom identity claim, so it sees only that "
                "tenant's rows. Query the views, never the base tables."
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
    query_identity=QueryIdentityConfig(
        # trusted_callers enables the custom-claim path: the app service
        # principal's OAuth token is minted with custom_claim=<tenant_id>, and
        # the view filters on current_oauth_custom_identity_claim(). On
        # Databricks Apps the service principal's OAuth credentials are
        # injected automatically.
        trusted_callers=[GATEWAY_CALLER],
        warehouse_id=WAREHOUSE_ID,
        claim_header="X-Tenant-Id",
        views=[f"{CATALOG}.{SCHEMA}.orders_v"],
        base_tables=[f"{CATALOG}.{SCHEMA}.orders"],
    ),
)

agent.configure(
    description=(
        "Multi-tenant order Q&A: a trusted caller naming a tenant runs queries "
        "as the app service principal's token carrying the tenant's custom "
        "identity claim, and Unity Catalog row filtering decides which rows "
        "come back; other callers run as themselves."
    ),
)
