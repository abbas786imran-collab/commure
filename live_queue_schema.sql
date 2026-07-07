-- Live Queue tables (used by live_queue_server.py).
-- These are created automatically on backend startup; this file is provided so
-- you can inspect or create them by hand. Run AFTER schema_load.sql.
USE commure;

CREATE TABLE IF NOT EXISTS live_state (
  id        TINYINT PRIMARY KEY,        -- always 1 (single row)
  sim_clock DOUBLE  NOT NULL,           -- simulated "now" (epoch seconds)
  note_seq  INT     NOT NULL DEFAULT 0  -- last note id number issued
);

CREATE TABLE IF NOT EXISTS live_notes (
  id                 VARCHAR(16) PRIMARY KEY,   -- e.g. 'N0001'
  specialty          VARCHAR(60),
  ehr_system         VARCHAR(40),
  sla_tier           INT,                        -- 12 / 24 / 48
  note_text          TEXT,
  submitted_at       DOUBLE,                     -- epoch seconds
  sla_deadline       DOUBLE,                     -- submitted_at + sla_tier hours
  assigned_mds       VARCHAR(20),                -- mds_id or 'UNIVERSAL_POOL'
  opened             TINYINT DEFAULT 0,
  completed          TINYINT DEFAULT 0,
  paired             TINYINT DEFAULT 0,          -- T-25 pair protocol engaged
  level              VARCHAR(12) DEFAULT 'GREEN',-- GREEN/AMBER/RED/CRITICAL
  score              INT NULL,                   -- Match Score 1 total
  reason             VARCHAR(120),
  bd_turnaround      INT NULL, bd_specialty INT NULL, bd_ehr INT NULL, bd_timezone INT NULL,
  bd_specialty_match VARCHAR(16), bd_ehr_match VARCHAR(16), bd_util_after DOUBLE NULL,
  prov_timezone      VARCHAR(8), prov_avg_notes INT, prov_batch TINYINT,   -- backend-filled provider fields
  completed_at       DOUBLE NULL,
  created_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  KEY idx_assigned (assigned_mds),
  KEY idx_completed (completed)
);

CREATE TABLE IF NOT EXISTS live_events (
  id    INT AUTO_INCREMENT PRIMARY KEY,
  t     DOUBLE,          -- sim clock at the time of the event
  level INT,             -- alert level 1 / 2 / 3
  msg   VARCHAR(255)
);

INSERT IGNORE INTO live_state (id, sim_clock, note_seq)
  VALUES (1, UNIX_TIMESTAMP(), 0);
