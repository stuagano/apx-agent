# Tenant SQL

Moved. Per-tenant SQL credentials and the single identity setting that
replaces tenant mode (`query_identity=`, #1448) now live on the identity
page: [identity-passthrough.md](identity-passthrough.md#one-identity-setting-query_identity).

- Declaration, resolution order, and the per-tool-kind decision table:
  [identity-passthrough.md](identity-passthrough.md#one-identity-setting-query_identity)
- The custom-claim path in Unity Catalog (view and ABAC policy SQL, NULL-safety
  rules, grants, doctor checks):
  [identity-passthrough.md](identity-passthrough.md#the-custom-claim-path-in-unity-catalog)
- Bring-your-own token providers (`tenant_sql=`, deprecated) and per-tenant
  service principals:
  [identity-passthrough.md](identity-passthrough.md#advanced-escape-hatches)

Runnable example: [`python/examples/tenant-sql-agent/`](../../python/examples/tenant-sql-agent/).
