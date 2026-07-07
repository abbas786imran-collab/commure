"""
Minimal REST API bridging the browser UI to MySQL. The React app can't talk to
MySQL directly, so it fetches JSON from here.

    pip install flask flask-cors sqlalchemy pymysql pandas
    python3 api_server.py           # serves on http://localhost:5001

Endpoints:
    GET  /api/providers   -> providers (adds timezone=EST, batch_sending as bool)
    GET  /api/mds         -> MDS roster (primary+secondary skills, universal_pool)
    POST /api/run         -> run engine, persist to match_results, return summary
    GET  /api/health
"""
import os
import pandas as pd
from flask import Flask, jsonify, request
from flask_cors import CORS
from sqlalchemy import create_engine, text
from matching_algorithm import Provider, MDS, run_matching
from db_matcher import get_engine, MDS_SQL_GREENFIELD, MDS_SQL_LIVE, PROV_SQL, RESULTS_DDL

app = Flask(__name__)
CORS(app)  # allow the Vite dev server (localhost:5173) to call us

@app.get("/api/health")
def health():
    return jsonify(status="ok")

@app.get("/api/providers")
def providers():
    df = pd.read_sql(PROV_SQL, get_engine())
    df["timezone"] = "EST"
    # normalize ENUM('batch','single') to a real boolean for the JS engine
    df["batch_sending"] = df["batch_sending"].astype(str).str.strip().str.lower().eq("batch")
    return jsonify(df.to_dict(orient="records"))

@app.get("/api/mds")
def mds():
    # Greenfield roster: the browser matches from scratch, so current_notes = 0 and
    # there's no dependency on the (optional) assignments table. Map the DB's
    # primary_* columns to the specialty/ehr_system names the JS engine expects,
    # and pass secondaries + universal_pool straight through.
    df = pd.read_sql(text(MDS_SQL_GREENFIELD), get_engine())
    df = df.rename(columns={"primary_specialty": "specialty", "primary_ehr": "ehr_system"})
    df["secondary_specialty"] = df["secondary_specialty"].fillna("")
    df["secondary_ehr"] = df["secondary_ehr"].fillna("")
    df["universal_pool"] = (df["universal_pool"].astype(str).str.strip().str.lower()
                              .isin(["yes", "true", "1"]))
    df["current_notes"] = df["current_notes"].astype(int)
    df["timezone"] = "EST"
    return jsonify(df.to_dict(orient="records"))

@app.post("/api/run")
def run():
    live = bool(request.args.get("live"))
    eng = get_engine()
    pdf = pd.read_sql(PROV_SQL, eng)
    mdf = pd.read_sql(text(MDS_SQL_LIVE if live else MDS_SQL_GREENFIELD), eng)
    providers = [Provider(r.provider_id, r.provider_name, r.specialty, r.ehr_system,
                          int(r.turnaround_hours), str(r.batch_sending).lower()=="batch",
                          int(r.avg_notes_per_day), "EST") for r in pdf.itertuples()]
    mds_list = [MDS(r.mds_id, r.mds_name, r.primary_specialty, r.primary_ehr,
                    int(r.capacity_notes_per_day),
                    current_notes=int(r.current_notes) if live else 0,
                    secondary_specialty=str(r.secondary_specialty or ""),
                    secondary_ehr=str(r.secondary_ehr or ""),
                    universal_pool=str(r.universal_pool).strip().lower() in ("yes", "true", "1"),
                    timezone="EST")
                for r in mdf.itertuples()]
    results = run_matching(providers, mds_list)
    _is_pool = lambda r: r.mds_id == "UNIVERSAL_POOL" or str(r.reason).startswith("Universal Pool")
    matched = [r for r in results if not _is_pool(r)]
    rows = pd.DataFrame([{ "provider_id": r.provider_id, "mds_id": r.mds_id,
        "note_index": r.note_index, "total_notes": r.total_notes, "score": r.score,
        "turnaround_pts": r.turnaround_pts, "specialty_pts": r.specialty_pts,
        "ehr_pts": r.ehr_pts, "timezone_pts": r.timezone_pts,
        "util_after": round(r.util_after,4), "reason": r.reason } for r in results])
    with eng.begin() as c:
        c.execute(text(RESULTS_DDL)); c.execute(text("TRUNCATE TABLE match_results"))
    rows.to_sql("match_results", eng, if_exists="append", index=False)
    return jsonify(routed=len(results), matched=len(matched),
                   pooled=len(results)-len(matched),
                   avg_score=round(sum(r.score for r in matched)/max(len(matched),1),1),
                   mode="live" if live else "greenfield")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001)
