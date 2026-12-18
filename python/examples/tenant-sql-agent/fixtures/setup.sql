-- tenant-sql-agent — fixture data (fully synthetic)
-- Creates the schema, a base orders table tagged per tenant, a claim-filtered
-- dynamic view, grants, and sample rows for two fake tenants (acme and
-- globex). Run via: bash fixtures/run_setup.sh
--
-- Replace <catalog> and <schema> with your Unity Catalog values, and
-- <service-principal> with the application id of the service principal whose
-- OAuth credentials the app uses (the app service principal when deployed).
-- Example: CATALOG=my_catalog SCHEMA=tenant_demo bash fixtures/run_setup.sh
--
-- The warehouse must run DBR 19+ — current_oauth_custom_identity_claim() is
-- not available below that.

CREATE SCHEMA IF NOT EXISTS <catalog>.<schema>;

-- ----------------------------------------------------------------------
-- orders — the base table. The service principal must NOT get SELECT on it
-- directly: reading it unfiltered bypasses row-level filtering.
-- ----------------------------------------------------------------------
CREATE OR REPLACE TABLE <catalog>.<schema>.orders (
  order_id   STRING,
  tenant_id  STRING,
  item       STRING,
  amount     DECIMAL(10,2),
  ordered_at TIMESTAMP
) USING DELTA;

INSERT INTO <catalog>.<schema>.orders VALUES
  ('ORD-0001', 'acme',   'anvil',        199.99, TIMESTAMP '2026-01-05 09:14:00'),
  ('ORD-0002', 'acme',   'bird seed',     14.50, TIMESTAMP '2026-01-11 16:02:00'),
  ('ORD-0003', 'acme',   'rocket skates', 89.95, TIMESTAMP '2026-02-02 11:47:00'),
  ('ORD-0004', 'globex', 'lazy susan',    42.00, TIMESTAMP '2026-01-07 13:30:00'),
  ('ORD-0005', 'globex', 'spork set',     11.25, TIMESTAMP '2026-01-19 08:05:00'),
  ('ORD-0006', 'globex', 'door stop',      7.99, TIMESTAMP '2026-02-09 17:55:00');

-- ----------------------------------------------------------------------
-- orders_v — the dynamic view the app reads. apx-agent mints the service
-- principal's token with custom_claim=<tenant_id>, and the view keeps exactly
-- the rows whose tenant_id equals the claim. The '=' comparison is the point:
-- a token without a claim reads NULL, and NULL never equals anything, so
-- unclaimed tokens (for example the workspace SQL editor) see no rows.
-- Never write this as 'IS NULL OR', coalesce(claim, tenant_id), or '<=>' —
-- those leak every row when the claim is NULL.
-- ----------------------------------------------------------------------
CREATE OR REPLACE VIEW <catalog>.<schema>.orders_v AS
SELECT order_id, tenant_id, item, amount, ordered_at
FROM <catalog>.<schema>.orders
WHERE tenant_id = current_oauth_custom_identity_claim();

-- The service principal reads the view only, never the base table.
GRANT SELECT ON VIEW <catalog>.<schema>.orders_v TO `<service-principal>`;

-- ----------------------------------------------------------------------
-- Alternative: an ABAC policy on the schema (better when other principals
-- also query the tables — and the documented choice for a Genie Agent).
-- Tag the tenant column, filter by the claim, and scope the policy to the
-- service principal:
--
--   ALTER TABLE <catalog>.<schema>.orders ALTER COLUMN tenant_id SET TAGS ('tenant');
--   CREATE OR REPLACE FUNCTION <catalog>.<schema>.claim_filter(tenant STRING)
--   RETURNS BOOLEAN
--   RETURN tenant = current_oauth_custom_identity_claim();
--   CREATE POLICY tenant_claim_filter
--   ON SCHEMA <catalog>.<schema>
--   ROW FILTER <catalog>.<schema>.claim_filter
--   TO `<service-principal>`
--   FOR TABLES
--   MATCH COLUMNS has_tag('tenant') AS c
--   USING COLUMNS (c);
--   GRANT SELECT ON TABLE <catalog>.<schema>.orders TO `<service-principal>`;
--
-- Pick one pattern. This example uses the view, and agent.py declares it in
-- query_identity.views / query_identity.base_tables so `apx-agent doctor
-- --online` can check the grants.
-- ----------------------------------------------------------------------

-- Reminder (cannot be done in SQL): the service principal also needs
-- CAN USE on the warehouse pinned in agent.py. Grant it in the warehouse's
-- permissions UI or via the permissions API.

-- Verify: query as a token carrying custom_claim=acme (for example via the
-- app) and only acme rows come back; any token without a claim sees none.
SELECT tenant_id, count(*) AS rows_visible
FROM <catalog>.<schema>.orders_v
GROUP BY tenant_id;
