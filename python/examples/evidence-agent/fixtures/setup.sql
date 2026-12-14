-- evidence-agent — fixture data (fully synthetic)
-- Creates the schema, a players table, and a per-game stats table with sample
-- rows. No row filtering here — the example's story is the answer contract,
-- not tenant isolation (see tenant-sql-agent for that). Run via:
--   CATALOG=my_catalog SCHEMA=evidence_demo PROFILE=... WAREHOUSE=... bash fixtures/run_setup.sh
--
-- Readers use their own Unity Catalog grants (the agent runs every query as
-- the calling user). Grant SELECT on the two tables to whoever may ask.

CREATE SCHEMA IF NOT EXISTS <catalog>.<schema>;

CREATE OR REPLACE TABLE <catalog>.<schema>.players (
  player_id STRING,
  player_name STRING,
  team STRING,
  position STRING
) USING DELTA;

INSERT INTO <catalog>.<schema>.players VALUES
  ('p01', 'A. Novak',   'Comets',  'guard'),
  ('p02', 'B. Okafor',  'Comets',  'forward'),
  ('p03', 'C. Lindqvist','Meteors','guard'),
  ('p04', 'D. Marsh',   'Meteors', 'center'),
  ('p05', 'E. Talwar',  'Comets',  'center'),
  ('p06', 'F. Reyes',   'Meteors', 'forward');

CREATE OR REPLACE TABLE <catalog>.<schema>.game_stats (
  game_id STRING,
  player_id STRING,
  game_date DATE,
  points INT,
  rebounds INT,
  assists INT
) USING DELTA;

INSERT INTO <catalog>.<schema>.game_stats VALUES
  ('g001', 'p01', DATE '2026-01-05', 33, 4, 9),
  ('g001', 'p02', DATE '2026-01-05', 18, 7, 2),
  ('g001', 'p03', DATE '2026-01-05', 24, 3, 11),
  ('g002', 'p01', DATE '2026-01-12', 29, 5, 7),
  ('g002', 'p04', DATE '2026-01-12', 21, 12, 1),
  ('g002', 'p05', DATE '2026-01-12', 12, 9, 0),
  ('g003', 'p03', DATE '2026-01-19', 27, 2, 8),
  ('g003', 'p06', DATE '2026-01-19', 15, 6, 3),
  ('g003', 'p01', DATE '2026-01-19', 31, 4, 10),
  ('g004', 'p02', DATE '2026-01-26', 22, 8, 4),
  ('g004', 'p04', DATE '2026-01-26', 19, 11, 2),
  ('g004', 'p06', DATE '2026-01-26', 17, 5, 5);

-- Verify: two tables, six players, twelve stat rows.
SELECT 'players' AS table_name, count(*) AS rows_loaded FROM <catalog>.<schema>.players
UNION ALL
SELECT 'game_stats', count(*) FROM <catalog>.<schema>.game_stats;
