-- tenant-sql-agent — fixture data (fully synthetic)
-- Creates the schema, a base orders table tagged per tenant, a row filter
-- function, a dynamic view, grants, and sample rows for two fake tenants
-- (acme and globex). Run via: bash fixtures/run_setup.sh
--
-- Replace <catalog> and <schema> with your Unity Catalog values before running.
-- Example: CATALOG=my_catalog SCHEMA=tenant_demo bash fixtures/run_setup.sh
--
-- Principals below are placeholders: one account group per tenant
-- (tenant-acme-readers, tenant-globex-readers). Create the groups at the
-- account level and put each tenant's user / service principal in its group.

CREATE SCHEMA IF NOT EXISTS <catalog>.<schema>;

-- ----------------------------------------------------------------------
-- orders — the base table. Tenants must NOT get SELECT on it directly:
-- reading it as an unfiltered identity bypasses row-level filtering.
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
-- Row filter function — true when the querying identity belongs to the
-- account group for the row's tenant.
-- ----------------------------------------------------------------------
CREATE OR REPLACE FUNCTION <catalog>.<schema>.tenant_matches(tenant STRING)
RETURN is_account_group_member(concat('tenant-', tenant, '-readers'));

-- ----------------------------------------------------------------------
-- orders_v — the dynamic view tenants read. Each tenant token's principal is
-- a member of exactly one tenant-<name>-readers group, so the predicate keeps
-- exactly that tenant's rows.
-- ----------------------------------------------------------------------
CREATE OR REPLACE VIEW <catalog>.<schema>.orders_v AS
SELECT order_id, tenant_id, item, amount, ordered_at
FROM <catalog>.<schema>.orders
WHERE is_account_group_member(concat('tenant-', tenant_id, '-readers'));

-- Tenants read the view only, never the base table.
GRANT SELECT ON VIEW <catalog>.<schema>.orders_v TO `tenant-acme-readers`;
GRANT SELECT ON VIEW <catalog>.<schema>.orders_v TO `tenant-globex-readers`;

-- ----------------------------------------------------------------------
-- Alternative: a row filter on the base table itself (Option A in
-- docs/safety/tenant-sql-how-it-works.md). With the filter set, SELECT on the
-- table is safe — the filter applies to every read:
--
--   ALTER TABLE <catalog>.<schema>.orders SET ROW FILTER
--     <catalog>.<schema>.tenant_matches ON (tenant_id);
--   GRANT SELECT ON TABLE <catalog>.<schema>.orders TO `tenant-acme-readers`;
--
-- Pick one pattern. This example uses the view (Option B), and agent.py
-- declares it in tenant_sql.views / tenant_sql.base_tables so
-- `apx-agent doctor --online` can check the grants.
-- ----------------------------------------------------------------------

-- Reminder (cannot be done in SQL): the tenant credentials also need
-- CAN USE on the warehouse pinned in agent.py. Grant it in the warehouse's
-- permissions UI or via the permissions API for each tenant principal
-- (or a shared group they all belong to).

-- Verify: run as a member of tenant-acme-readers and only acme rows come back.
SELECT tenant_id, count(*) AS rows_visible
FROM <catalog>.<schema>.orders_v
GROUP BY tenant_id;
