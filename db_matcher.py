"""
MySQL integration for the Provider-to-MDS matcher.

Reads providers + MDS straight from MySQL, runs the engine, and writes the plan
back to a `match_results` table. No CSVs involved. Greenfield (default) assigns
from scratch and never reads `assignments`; `--live` derives current load from it.

Connection comes from env vars (defaults shown):
    DB_HOST=127.0.0.1  DB_PORT=3306  DB_USER=commure  DB_PASS=commure  DB_NAME=commure

Usage:
    python3 db_matcher.py            # greenfield re-match (MDS start at 0)
    python3 db_matcher.py --live     # match on top of current DB load
Requires: sqlalchemy, pymysql, pandas.
"""
import os, sys, time
import pandas as pd
from sqlalchemy import create_engine, text
from matching_algorithm import Provider, MDS, run_matching

def get_engine():
    u = os.getenv("DB_USER", "commure"); p = os.getenv("DB_PASS", "commure")
    h = os.getenv("DB_HOST", "127.0.0.1"); port = os.getenv("DB_PORT", "3306")
    db = os.getenv("DB_NAME", "commure")
    return create_engine(f"mysql+pymysql://{u}:{p}@{h}:{port}/{db}")

_MDS_COLS = """m.mds_id, m.mds_name,
       m.primary_specialty, m.secondary_specialty,
       m.primary_ehr, m.secondary_ehr, m.universal_pool,
       m.capacity_notes_per_day"""

# Greenfield (default): the matcher assigns from scratch, so no assignments table
# is read — every MDS starts at 0. Works even if the table doesn't exist.
MDS_SQL_GREENFIELD = f"SELECT {_MDS_COLS}, 0 AS current_notes FROM mds m"

# Live (--live): derive current load = SUM(avg_daily_notes_assigned) per MDS.
MDS_SQL_LIVE = f"""
SELECT {_MDS_COLS},
       COALESCE(SUM(a.avg_daily_notes_assigned), 0) AS current_notes
FROM mds m
LEFT JOIN assignments a ON a.mds_id = m.mds_id
GROUP BY {_MDS_COLS}
"""
PROV_SQL = "SELECT * FROM providers"

RESULTS_DDL = """
CREATE TABLE IF NOT EXISTS match_results (
  id             INT AUTO_INCREMENT PRIMARY KEY,
  run_ts         DATETIME DEFAULT CURRENT_TIMESTAMP,
  provider_id    VARCHAR(10),
  mds_id         VARCHAR(20),
  note_index     INT,
  total_notes    INT,
  score          INT,
  turnaround_pts INT, specialty_pts INT, ehr_pts INT, timezone_pts INT,
  util_after     DECIMAL(6,4),
  reason         VARCHAR(80),
  KEY idx_provider (provider_id), KEY idx_mds (mds_id)
)"""

def main(live: bool):
    eng = get_engine()
    prov_df = pd.read_sql(PROV_SQL, eng)
    mds_df  = pd.read_sql(text(MDS_SQL_LIVE if live else MDS_SQL_GREENFIELD), eng)
    print(f"Loaded from MySQL: {len(prov_df)} providers, {len(mds_df)} MDS "
          f"({int((mds_df.current_notes>0).sum())} carry live load)")

    providers = [Provider(r.provider_id, r.provider_name, r.specialty, r.ehr_system,
                          int(r.turnaround_hours), str(r.batch_sending).lower() == "batch",
                          int(r.avg_notes_per_day), "EST")            # DB has no timezone -> EST
                 for r in prov_df.itertuples()]
    mds_list = [MDS(r.mds_id, r.mds_name, r.primary_specialty, r.primary_ehr,
                    int(r.capacity_notes_per_day),
                    current_notes=int(r.current_notes) if live else 0,
                    secondary_specialty=str(r.secondary_specialty or ""),
                    secondary_ehr=str(r.secondary_ehr or ""),
                    universal_pool=str(r.universal_pool).strip().lower() in ("yes", "true", "1"),
                    timezone="EST")
                for r in mds_df.itertuples()]

    t0 = time.time(); results = run_matching(providers, mds_list); dt = time.time() - t0
    _is_pool = lambda r: r.mds_id == "UNIVERSAL_POOL" or str(r.reason).startswith("Universal Pool")
    matched = [r for r in results if not _is_pool(r)]
    pooled  = [r for r in results if _is_pool(r)]
    print(f"Engine ({'live-load' if live else 'greenfield'}): routed {len(results)} notes in {dt:.1f}s "
          f"-> {len(matched)} matched, {len(pooled)} to pool, "
          f"avg score {sum(r.score for r in matched)/max(len(matched),1):.1f}")

    # write the plan back to MySQL
    rows = pd.DataFrame([{
        "provider_id": r.provider_id, "mds_id": r.mds_id,
        "note_index": r.note_index, "total_notes": r.total_notes, "score": r.score,
        "turnaround_pts": r.turnaround_pts, "specialty_pts": r.specialty_pts,
        "ehr_pts": r.ehr_pts, "timezone_pts": r.timezone_pts,
        "util_after": round(r.util_after, 4), "reason": r.reason,
    } for r in results])
    with eng.begin() as c:
        c.execute(text(RESULTS_DDL))
        c.execute(text("TRUNCATE TABLE match_results"))
    rows.to_sql("match_results", eng, if_exists="append", index=False)
    print(f"Wrote {len(rows)} rows to match_results. Query it, e.g.:")
    print("  SELECT mds_id, COUNT(*) notes, ROUND(AVG(score),1) avg_score "
          "FROM match_results GROUP BY mds_id ORDER BY notes DESC LIMIT 5;")

if __name__ == "__main__":
    main(live="--live" in sys.argv)
