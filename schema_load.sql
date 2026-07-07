-- Commure dataset — MySQL schema matching the company sample structure.
-- Tables: providers, mds (both required) + assignments (OPTIONAL).
-- Greenfield matching assigns from scratch and never reads `assignments`; the
-- table is created but left empty, and only populated for a --live run.

CREATE DATABASE IF NOT EXISTS commure
  CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE commure;

DROP TABLE IF EXISTS assignments;
DROP TABLE IF EXISTS providers;
DROP TABLE IF EXISTS mds;

CREATE TABLE providers (
  provider_id       VARCHAR(10) PRIMARY KEY,
  provider_name     VARCHAR(80) NOT NULL,
  specialty         VARCHAR(60) NOT NULL,
  ehr_system        VARCHAR(40) NOT NULL,
  turnaround_hours  INT NOT NULL,             -- 12 / 24 / 48
  batch_sending     ENUM('batch','single') NOT NULL,
  avg_notes_per_day INT NOT NULL,
  INDEX idx_specialty (specialty),
  INDEX idx_ehr (ehr_system)
);

CREATE TABLE mds (
  mds_id                 VARCHAR(10) PRIMARY KEY,
  mds_name               VARCHAR(80) NOT NULL,
  primary_specialty      VARCHAR(60) NOT NULL,
  secondary_specialty    VARCHAR(60) NOT NULL DEFAULT '',   -- 'All' for universal-pool MDS
  primary_ehr            VARCHAR(40) NOT NULL,
  secondary_ehr          VARCHAR(40) NOT NULL DEFAULT '',   -- 'All' for universal-pool MDS
  capacity_notes_per_day INT NOT NULL,
  universal_pool         ENUM('Yes','No') NOT NULL DEFAULT 'No',
  INDEX idx_primary_specialty (primary_specialty),
  INDEX idx_secondary_specialty (secondary_specialty),
  INDEX idx_primary_ehr (primary_ehr),
  INDEX idx_secondary_ehr (secondary_ehr),
  INDEX idx_universal (universal_pool)
);

-- OPTIONAL — needed only for a --live run (matching on top of existing load).
-- Kept empty for greenfield; the matcher does not read it.
CREATE TABLE assignments (
  provider_id              VARCHAR(10) NOT NULL,
  mds_id                   VARCHAR(10) NOT NULL,
  avg_daily_notes_assigned INT NOT NULL,
  PRIMARY KEY (provider_id),                   -- one active assignment per provider
  FOREIGN KEY (provider_id) REFERENCES providers(provider_id),
  FOREIGN KEY (mds_id)      REFERENCES mds(mds_id),
  INDEX idx_mds (mds_id)
);

-- --- load the CSVs --------------------------------------------------------
-- Requires local_infile enabled. Run from the folder holding the CSVs, e.g.:
--   mysql --local-infile=1 -u root -p commure < schema_load.sql
-- If LOAD DATA is blocked on your server, import the CSVs via your GUI
-- (Workbench / TablePlus / DBeaver) instead — same three files.

LOAD DATA LOCAL INFILE 'providers.csv' INTO TABLE providers
  FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '"'
  LINES TERMINATED BY '\n' IGNORE 1 LINES;

-- mds.csv header order: mds_id, mds_name, primary_specialty, secondary_specialty,
--                        primary_ehr, secondary_ehr, capacity_notes_per_day, universal_pool
LOAD DATA LOCAL INFILE 'mds.csv' INTO TABLE mds
  FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '"'
  LINES TERMINATED BY '\n' IGNORE 1 LINES
  (mds_id, mds_name, primary_specialty, secondary_specialty,
   primary_ehr, secondary_ehr, capacity_notes_per_day, universal_pool);

-- OPTIONAL — greenfield does NOT need this. Uncomment only for a --live run to
-- load a pre-existing assignment snapshot (assignments.csv must be present):
-- LOAD DATA LOCAL INFILE 'assignments.csv' INTO TABLE assignments
--   FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '"'
--   LINES TERMINATED BY '\n' IGNORE 1 LINES;

-- --- sanity queries -------------------------------------------------------
-- SELECT COUNT(*) FROM providers;   -- 600
-- SELECT COUNT(*) FROM mds;         -- 500
-- The queries below assume a --live load has populated `assignments`;
-- they return 0 / divide-by-zero on an empty (greenfield) table.
-- SELECT COUNT(DISTINCT mds_id) FROM assignments;  -- ~374 active when loaded

-- Universal-pool roster (should be ~10):
-- SELECT mds_id, mds_name, primary_specialty, primary_ehr
--   FROM mds WHERE universal_pool = 'Yes';

-- Skill coverage (primary + certified secondary) per specialty:
-- SELECT primary_specialty AS specialty, COUNT(*) AS as_primary FROM mds GROUP BY primary_specialty;
-- SELECT secondary_specialty AS specialty, COUNT(*) AS as_secondary
--   FROM mds WHERE secondary_specialty NOT IN ('', 'All') GROUP BY secondary_specialty;

-- MDS utilization (the overload signal):
-- SELECT m.mds_id, m.mds_name, m.primary_specialty,
--        COALESCE(SUM(a.avg_daily_notes_assigned),0) AS load_per_day,
--        m.capacity_notes_per_day,
--        ROUND(100*COALESCE(SUM(a.avg_daily_notes_assigned),0)/m.capacity_notes_per_day,1) AS util_pct
--   FROM mds m LEFT JOIN assignments a ON a.mds_id = m.mds_id
--  GROUP BY m.mds_id ORDER BY util_pct DESC;

-- Effective ratio:
-- SELECT (SELECT COUNT(*) FROM providers) /
--        (SELECT COUNT(DISTINCT mds_id) FROM assignments) AS effective_ratio;
