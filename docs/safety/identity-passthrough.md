# Identity

One page for the identity a query runs as. The short version: declare
[`query_identity=`](#one-identity-setting-query_identity) once on the agent,
and apx-agent resolves the query identity from the caller, per request — an
external user or tenant named by a trusted caller, the signed-in Databricks
user, or the app service principal.

For every hop that supports user-token forwarding, the calling user's OAuth context flows through the agent's governed tool and data paths. Those calls run as the user — not as a shared service principal — and Unity Catalog enforces *their* grants on *their* data. This is not a universal claim about every outbound API or downstream model call: background/M2M paths and cross-app model calls remain app-scoped. No auth code is needed at the tool level; the framework handles capture, propagation, and resolution. See [the cross-app scope limit](#scope-limit-cross-app-model-calls).

In Databricks Apps, the user's OAuth token arrives as `X-Forwarded-Access-Token`. The framework captures it at the middleware boundary, propagates it through the async context, and resolves it at supported outbound calls.

```python
def get_table_lineage(table_full_name: str, ws: Dependencies.Workspace) -> dict:
    """Get upstream sources that feed into this table."""
    # ws is a per-request WorkspaceClient scoped to the calling user.
    # All Databricks API calls through ws run with that user's grants.
    rows = run_sql(ws, f"SELECT ... WHERE target = '{table_full_name}'")
    return {"target": table_full_name, "upstream_sources": rows}
```

## Resolution order

| Priority | Source | When it's used |
|----------|--------|---------------|
| 1 | Per-request OBO context | Interactive — user hits the app, their token flows through |
| 2 | Explicit headers | Caller passes auth directly (testing, manual invocation) |
| 3 | `DATABRICKS_TOKEN` env var | Local dev with a static PAT |
| 4 | M2M OAuth (`DATABRICKS_CLIENT_ID` + `DATABRICKS_CLIENT_SECRET`) | Background jobs, workflows — no user present |

When deployed to Databricks Apps and called from a trusted Databricks surface (Genie, or a Supervisor that routes to the App as a sub-agent) that supplies caller identity, the calling user's identity can thread through the agent and its sub-agents — scoped to the declared resources at every supported hop.

## One identity setting: `query_identity=`

Declare identity once on the agent; apx-agent picks the query identity from
the caller, resolved per request:

1. **A trusted caller names an external user or tenant.** The authenticated
   upstream caller is in `trusted_callers`, and the request carries a value in
   `claim_field` (default `tenant_id`, read from `custom_inputs` or the
   invocation input) or `claim_header`. SQL tools then run as the **app
   service principal with that value as the OAuth custom identity claim**
   (`custom_claim=<value>`), so a dynamic view or ABAC policy on
   `current_oauth_custom_identity_claim()` filters rows.
2. **A Databricks user calls** (an Apps OBO token is present): tools run as
   that user, as above.
3. **Neither is present:** tools run as the app service principal.

A named claim always wins, and it is honored only from a trusted caller: an
anonymous or untrusted caller naming one is refused before any SQL runs —
never silently demoted to another identity.

```python
from apx_agent import Agent, QueryIdentityConfig, sql_tool

agent = Agent(
    tools=[sql_tool(tenant=True)],
    query_identity=QueryIdentityConfig(
        trusted_callers=["gateway-app-sp"],  # enables the claim path (case 1)
        warehouse_id="abc123",               # pinned; never auto-selected
        claim_header="X-Tenant-Id",          # optional; needed on /tools and MCP routes
        views=["my_catalog.tenant_data.orders_v"],      # for doctor's grant check
        base_tables=["my_catalog.tenant_data.orders"],  # for doctor's grant check
    ),
)
```

With no `trusted_callers`, the claim path is off and only cases 2 and 3 apply
— the default behavior, declared explicitly. Declaring claim settings
(`warehouse_id`, `claim_header`, …) with an empty `trusted_callers` is a
misconfiguration: no caller can name a value, so the claim path would never
run. `apx-agent doctor` fails on it.

Where each value comes from depends on the route; the caller identity is
always read from a source the client cannot spoof:

| Route | Claim read from | Caller identity read from |
|---|---|---|
| Durable agent server | invocation input field (`claim_field`) | the runtime's verified request user |
| Responses agent | `custom_inputs` or `claim_header` | `X-Forwarded-User` / `X-Forwarded-Email` |
| ChatAgent (`/invocations`) | `custom_inputs` or `claim_header` | `X-Forwarded-User` / `X-Forwarded-Email` on that route, never `custom_inputs` |
| `/tools/<name>` and MCP `call_tool` | `claim_header` only | `X-Forwarded-User` / `X-Forwarded-Email` |

If field and header are both present and disagree, the request is refused.
The claim never comes from the model, a tool argument, or a prompt — a tool
that exposes a tenant parameter to the model is refused at startup.

### Which identity each tool kind runs as

When the claim path is declared (`trusted_callers` non-empty):

| Tool kind | 1. Trusted caller names a claim | 2. Databricks user (OBO) | 3. Neither |
|---|---|---|---|
| `sql_tool(tenant=True)`, `Dependencies.TenantSql` | App service principal + `custom_claim=<value>`, on the pinned warehouse | The user, on the pinned warehouse | The app service principal, on the pinned warehouse |
| `Dependencies.Principal` / `Progress` / `State`; tools marked `tenant_safe` | Run — the principal is the `(caller, claim)` pair | Run | Run |
| Plain `sql_tool()`; `Dependencies.Sql` / `UserClient` / `Workspace` / `Client` / `Headers` / `Request`; UC function tools; MCP tools; Genie tools; remote sub-agents; `platform_tools` | **Refused at startup or deploy** (never mid-request) | — | — |

The refusal exists because those tool kinds cannot honor case 1: a plain
`sql_tool()` would run as the trusted caller (typically a gateway's service
principal, with its broad grants) and bypass the row filter, and Genie tools
run on the per-user client and do not carry the claim. The refusal lists
every offending tool with its reason, at compile time, at app startup, and in
`apx-agent doctor`. With no claim path declared, cases 2 and 3 behave exactly
as an agent with no `query_identity=` at all, and no tool is refused.

> **Genie:** the Genie Agents API does support custom claims, but every Genie
> conversation belongs to the service principal, so the app must track which
> user owns each conversation; that wiring is not built. Use
> `sql_tool(tenant=True)` against claim-filtered views or an ABAC policy
> instead.

### What is refused at request time

Refusal always happens **before any SQL runs**. On served HTTP routes
(`/invocations`, `/tools/<name>`) a refusal is an HTTP 403; the durable
runtime raises `TenantRefusedError`.

| Situation | Behavior |
|---|---|
| A claim named by an anonymous or untrusted caller | Refused |
| Field and header both present, different values | Refused |
| Claim value fails `claim_pattern`, or is not a valid claim (printable ASCII, not blank, at most 1,000 characters) | Refused before any token request |
| Token minting fails, or the minted token's claim does not match the request | Refused — never run as the wrong tenant |
| A2A `message/send` naming a claim | Refused — its task store is owned per upstream caller, not per claim |

A request naming **no** claim is never refused: it runs as the OBO user or
the app service principal. Claim-filtered views return no rows to a
claim-less token (`current_oauth_custom_identity_claim()` reads `NULL`, and
`NULL` never equals anything), so case 3 is safe by construction — as long as
the app service principal holds no direct read grants on the base tables (see
[the grants that make it safe](#the-grants-that-make-it-safe)).

### Session and memory scoping

Case 1 scopes everything the runtime keys: session and thread keys, durable
checkpoint threads, and the memory principal (`Dependencies.Principal`)
become the `(caller, claim)` pair — a JSON tuple, so no choice of caller or
claim string can collide with another pair. Two tenants behind one upstream
caller and the same session id never share state. Cases 2 and 3 are unscoped
— the user, or the app. The durable session-history route reads the caller's
own (unscoped) thread.

## The custom-claim path in Unity Catalog

With the claim path enabled, apx-agent mints the **app service principal's**
OAuth token with `custom_claim=<value>` ([OAuth custom identity
claims](https://docs.databricks.com/aws/en/dev-tools/auth/oauth-custom-identity-claims)),
so one service principal serves every tenant:

- The token is minted at `POST <workspace-url>/oidc/v1/token` with the client
  credentials grant (`scope=sql`, `custom_claim=<value>`), using the app
  service principal's OAuth credentials from the Databricks SDK config
  (`DATABRICKS_CLIENT_ID` / `DATABRICKS_CLIENT_SECRET`, injected on Databricks
  Apps). `claim_grant="token_exchange"` instead mints a plain
  service-principal token and exchanges it with the claim.
- The claim value is validated before the token request (printable ASCII, not
  blank, at most 1,000 characters); an invalid value is refused before any
  SQL runs. The minted token's claim is read back and must equal the request:
  an exchange on a token that already carries a claim keeps that claim and
  cannot set a different one — a mismatch is refused rather than run as the
  wrong tenant.
- Tokens are cached per claim value (refresh at 60s-to-live, 1024-entry LRU).
  Client secrets and tokens are never logged; claim values appear in logs
  only as audit hashes. Anyone holding the token can read the claim, so
  **never put secrets or sensitive data in it**.

### Filtering rows by the claim

On the warehouse, compare a column to `current_oauth_custom_identity_claim()`
with `=`. A token without a claim reads `NULL`, and `NULL` never equals
anything, so an unclaimed token sees no rows:

```sql
CREATE OR REPLACE VIEW my_catalog.tenant_data.orders_v AS
SELECT order_id, tenant_id, item, amount, ordered_at
FROM my_catalog.tenant_data.orders
WHERE tenant_id = current_oauth_custom_identity_claim();

GRANT SELECT ON VIEW my_catalog.tenant_data.orders_v TO `<service-principal>`;
```

Or an ABAC policy on the schema — the better choice when other principals
also query the tables, and the documented choice for a Genie Agent (an
author's own queries carry no claim and would see no rows through a
claim-filtered view):

```sql
ALTER TABLE my_catalog.tenant_data.orders ALTER COLUMN tenant_id SET TAGS ('tenant');

CREATE OR REPLACE FUNCTION my_catalog.tenant_data.claim_filter(tenant STRING)
RETURNS BOOLEAN
RETURN tenant = current_oauth_custom_identity_claim();

CREATE POLICY tenant_claim_filter
ON SCHEMA my_catalog.tenant_data
ROW FILTER my_catalog.tenant_data.claim_filter
TO `<service-principal>`
FOR TABLES
MATCH COLUMNS has_tag('tenant') AS c
USING COLUMNS (c);

GRANT SELECT ON TABLE my_catalog.tenant_data.orders TO `<service-principal>`;
```

Patterns that leak rows when the claim is `NULL` — never use them:
`claim IS NULL OR tenant_id = claim`, `tenant_id = coalesce(claim, tenant_id)`,
`(tenant_id = claim) IS NOT FALSE`, `(tenant_id <> claim) IS NOT TRUE`, and the
null-safe equality operator `<=>`. Use the claim only as a value to compare —
never in `RLIKE`, `IDENTIFIER`, or `EXECUTE IMMEDIATE`.

`current_oauth_custom_identity_claim()` requires **DBR 19+** on the
warehouse. Custom-claim tokens are honored by the **SQL Statement Execution
API** on a SQL warehouse (what apx-agent uses), **JDBC** to a SQL warehouse,
and the **Genie Agents API**. Surfaces that don't run on a custom-claim OAuth
token — for example the SQL editor in the workspace UI — carry no claim, so a
claim-filtered view shows them no rows. Claim-scoped SQL runs with warm-up
disabled; start the pinned warehouse out of band.

### The grants that make it safe

| Principal | Warehouse | Claim-filtered views | Base tables |
|---|---|---|---|
| App service principal | `CAN USE` on the pinned warehouse | `SELECT` | **no `SELECT` / `ALL PRIVILEGES`** |

If the app service principal can read the base tables, any SQL that runs as
the app — case 3 above, or a debug query — silently bypasses the row filter.
Declare `views` and `base_tables` so `apx-agent doctor --online` checks this:

| Finding | Status |
|---|---|
| The app service principal holds `SELECT` or `ALL PRIVILEGES` on a base table, granted on the table, its schema, or its catalog | FAIL |
| Doctor's own identity cannot list grants on an object (grants unverified), or an object is not found | WARN |
| No `views` or `base_tables` declared, offline, or no auth | SKIP |

Doctor reads Unity Catalog effective privileges, so grants inherited from the
schema or catalog are caught as well as direct table grants. It reads grants
as the identity running doctor and never changes them; run it as an owner, or
a user with `MANAGE` on these objects, to verify every grant.

## New permissions require reauthorization

Consent is a lifecycle, not a grant: the first browser open of the App URL
is what mints the user's OBO token, so that first visit is the consent step.
Adding a `user_api_scope` later requires every user to re-consent before
their token carries it.

Adding a `user_api_scope` or a new governed resource does not guarantee that
an existing browser session will show a consent dialog. The caller's OBO token
may still be an older grant. If a request fails with `Invalid scope` or
`required scopes`, re-authorize the App by opening its URL and approving the
permissions prompt; if the prompt is cached, revoke the App authorization in
Genie (or clear the browser cookies) and open it again. Then retry the request.

This is an OAuth/session lifecycle constraint, not a substitute for declaring
the required scope in the bundle. The runtime surfaces the same recovery hint
for SQL, Genie, and model-serving scope denials.
Lakebase (Postgres) and the Files API run as the App service principal,
not the user's OBO token, so they have no per-user consent lifecycle.

## Apps URL inbound auth

Call a deployed Databricks App as an API with a user-to-machine or
machine-to-machine OAuth access token (`Authorization: Bearer …`). Use
`apps_inbound_oauth_headers(oauth_token=...)`. PAT cannot invoke an Apps URL
(SSO). Do not send `DATABRICKS_TOKEN` at that URL.

- **Getting a token.** U2M: `databricks auth login --host <workspace-url>
  --profile <name>`, then `databricks auth token --profile <name>`. M2M: a
  service principal's client credentials (`DATABRICKS_CLIENT_ID` +
  `DATABRICKS_CLIENT_SECRET`), e.g. `WorkspaceClient().config.authenticate()`
  in the Databricks SDK.
- **Not an A2A hop.** This is how an external caller (eval, job, script)
  reaches the Apps URL. It is separate from A2A agent-to-agent hops, which
  forward the caller's identity per hop.
- **The caller is the data principal, user or service principal.** The Apps
  proxy forwards a token for *whoever called*, in `X-Forwarded-Access-Token`,
  with `X-Forwarded-User` = the user, or `<sp-id>@<workspace-id>` for a service
  principal. The durable target treats both the same way: tools that run on
  behalf of the caller run under that principal's Unity Catalog grants, and its
  runs are isolated from other callers
  (`test_native_service_principal_caller_is_its_own_request_principal`).
  `CAN_USE` on the App only lets the caller through the front door; it grants
  nothing in UC. Across A2A hops trust stays per-hop user OBO; see
  [../design/a2a-trust-model.md](../design/a2a-trust-model.md).

### What the app receives

Observed on a deployed App, calling it with a user token and with a service
principal's M2M token:

| | User caller | Service-principal caller |
|---|---|---|
| `X-Forwarded-Access-Token` | yes | yes |
| Token `sub` / who it acts as downstream | the user | the service principal |
| Token scopes | **downscoped** to the App's `user_api_scopes` (an `all-apis` CLI token arrives with only the declared scopes) | same |
| Caller's `Authorization` header | stripped before the app | stripped before the app |
| No `CAN_USE` on the App | — | **HTTP 401** (not 403) |

Declare the scopes the tools need (for example `sql`) in `user_api_scopes`;
the forwarded token carries nothing else.

### Per-tenant principals through token federation

A multi-tenant caller can also reach the App as a **service principal per
tenant** through token federation — an escape hatch, documented under
[Advanced](#per-tenant-principals-through-token-federation-advanced). For
per-tenant SQL row filtering, prefer the [custom-claim
path](#the-custom-claim-path-in-unity-catalog): one service principal serves
every tenant, with no federation policy and no 20-policy cap.

## App service principal and ACLs

Each app has a dedicated service principal. Copy its application id from the
Databricks Apps Authorization tab (doctor prints it when the app exists) and
grant Unity Catalog on that principal, not a personal SP. Keep CAN MANAGE on
the App object small; grant CAN USE to users who should run the agent.

## Workspace OAuth-scope allowlist

Workspace admins can restrict Apps OBO scopes (`allowedAppsUserApiScopes`).
`apx-agent doctor` and deploy read that setting and fail when the plan asks
for a blocked scope.

## M2M federation

This is about the **app's own** principal. Workload identity federation without
a client secret is unsupported for it: the app principal path is injected
`DATABRICKS_CLIENT_ID` + `DATABRICKS_CLIENT_SECRET` (`auth_type="oauth-m2m"`).
Do not fall back to `DATABRICKS_TOKEN` for that principal. Callers *into* the
App can use federation; see
[per-tenant principals](#per-tenant-principals-through-token-federation-advanced).

## Advanced: escape hatches

`query_identity=` covers the common cases. Two heavier patterns stay
supported, as documented escape hatches rather than first-class modes.

### Per-tenant principals through token federation (advanced)

A multi-tenant caller (a gateway or another service, outside Databricks) can
reach the App as a **service principal per tenant** without storing any
Databricks secret:

1. Create one service principal per tenant, granted only that tenant's catalog.
2. On each, add a [service principal federation policy](https://docs.databricks.com/aws/en/dev-tools/auth/oauth-federation-policy)
   that trusts your identity provider's issuer, requires an audience such as
   `databricks`, and matches a tenant claim (`subject_claim: "tenant_id"`,
   `subject: "<tenant>"`).
3. The caller [exchanges](https://docs.databricks.com/aws/en/dev-tools/auth/oauth-federation-exchange)
   the end user's identity-provider JWT at `/oidc/v1/token` with
   `client_id=<tenant service principal>`, then calls the App with the
   resulting token.

The exchange succeeds only if the JWT is signed by that issuer, carries the
audience, and its tenant claim matches that service principal's policy. A JWT
for tenant B presented for tenant A's service principal is rejected
(`TOKEN_SUBJECT_INVALID`), as is a wrong audience (`TOKEN_AUDIENCE_INVALID`)
or an edited token (`TOKEN_INVALID`). Isolation is then enforced by UC grants,
not by app code. Trade-offs: access is per tenant, not per user. The docs
recommend `sub` as the subject claim, so matching a tenant claim is a
deliberate exception. Each service principal allows at most 20 federation
policies. When per-tenant SQL row filtering is the goal, the [custom-claim
path](#the-custom-claim-path-in-unity-catalog) is the lighter answer: one
service principal, no federation policy, no 20-policy cap.

### Bring-your-own token providers (`tenant_sql=`, deprecated)

`tenant_sql=TenantSqlConfig(...)` is deprecated (#1448) and warns at setup;
use `query_identity=`. It keeps working, unchanged, as the escape hatch for
when the built-in custom-claim path does not fit — your own token service
issues a token per tenant. Two deliberate differences from
`query_identity=`:

- **Every request must name a tenant.** Tenant mode refuses a request with no
  tenant rather than run as the caller or the app service principal. There is
  no fallback credential of any kind, and `APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK`
  does not apply.
- **`provider="module:function"`** names your own callable, or the reserved
  `provider="apx:custom_claim"` for the same built-in minter
  `query_identity=` uses.

The provider contract: `(tenant_id: str) -> str | TenantToken`, called only
with a pattern-validated tenant id from a trusted caller. Return a
`TenantToken` with `expires_at` (epoch seconds) whenever your tokens carry a
real expiry — a bare `str` is cached for `default_ttl_s` (300s). Raise on
failure: any exception refuses the request before any SQL runs. Never return
an empty or expired token, and never log the token. Tokens are cached per
exact tenant id, behind a lock, refreshed with `refresh_before_s` (60s) of
lifetime remaining, bounded by `max_tenants` (1024) LRU — process-local, per
replica. `tenant_principal` names the UC principal your tenant credentials
act as, so `apx-agent doctor --online` can check its grants on `views` and
the warehouse. `TenantSqlConfig` keeps its strict tool rules: every tool must
use per-tenant credentials (`Dependencies.TenantSql`), be marked
`tenant_safe`, or the agent refuses to start; the durable session-history
route and A2A turns are refused.

## Scope limit: cross-app model calls

On an A2A hop between two Databricks Apps, supported caller-token forwarding lets the callee's tools and governed data calls run as the asking user. The callee's own LLM (FMAPI) calls do not: they run as the callee app's service principal, because each App authenticates outbound model traffic with its own credentials. Data access can be user-scoped per hop; model access is app-scoped. See [../multi-agent/a2a.md](../multi-agent/a2a.md) for the full auth path.
