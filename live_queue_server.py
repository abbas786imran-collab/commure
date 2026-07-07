"""
Live Queue backend for the Provider -> MDS matcher (Commure AI Scribe).

MySQL is the system of record. This build uses a small, legible demo roster:
6 doctors (providers) and 5 MDS, seeded into MySQL on first run, so you can watch
notes queue up and cascade through the watchdog.

Key behaviours
  - Doctor dropdown: pick a doctor -> the backend knows their specialty / EHR /
    SLA / capacity / timezone. The form auto-fills specialty/EHR/SLA (editable);
    capacity + timezone + batch stay backend-only.
  - Automatic timestamp: every note is stamped at submit time; SLA deadline =
    submit + SLA hours. The UI shows expiry and a live countdown.
  - Real-time clock: the sim clock advances in real wall-clock time, so the
    countdown ticks down on its own. Manual +5m/+30m/+1h jumps still work (to
    push notes into RED/CRITICAL quickly).
  - Always-on watchdog: a background thread runs the full ladder
    (T-120 -> T-60 -> T-45 -> T-25) every few seconds, with no clicking. A manual
    "Run watchdog" endpoint stays for an immediate cycle.

Tables (auto-created): demo_doctors, demo_mds, live_notes, live_events, live_state.
Connection reuses db_matcher.get_engine() (DB_HOST/PORT/USER/PASS/NAME env vars).

    pip install -r requirements-livequeue.txt
    python3 live_queue_server.py            # http://localhost:5002
"""
import time
import threading
from contextlib import contextmanager

import os
import pandas as pd
from flask import Flask, jsonify, request, send_from_directory, send_file
from flask_cors import CORS
from sqlalchemy import create_engine, text

from matching_algorithm import (
    Provider, MDS, MdsStatus,
    match_score_1, find_rescuer, estimate_projected_finish,
    SLA_CAPS,
)

# Map platform-provided MySQL vars (Railway/Render/etc.) onto the DB_* names the
# app already uses, so the same code runs locally and in the cloud unchanged.
for _src, _dst in {"MYSQLHOST": "DB_HOST", "MYSQLPORT": "DB_PORT", "MYSQLUSER": "DB_USER",
                   "MYSQLPASSWORD": "DB_PASS", "MYSQLDATABASE": "DB_NAME"}.items():
    if os.environ.get(_src) and not os.environ.get(_dst):
        os.environ[_dst] = os.environ[_src]

from db_matcher import get_engine

HERE = os.path.dirname(os.path.abspath(__file__))
FRONTEND_DIR = os.path.join(HERE, "matcher", "dist")
DASHBOARD_FILE = os.path.join(HERE, "queue_dashboard.html")

# ── Demo roster: 6 doctors + 5 MDS ────────────────────────────────────────────
# (doctor_id, name, specialty, ehr, sla_hours, capacity_notes_per_day, batch, tz)
DEMO_DOCTORS = [
    ("D1", "Dr. Adams",  "Cardiology",      "Epic",   12, 15, False, "EST"),
    ("D2", "Dr. Brown",  "Neurology",       "Cerner", 24, 10, False, "CST"),
    ("D3", "Dr. Carter", "Orthopedics",     "Epic",   48, 12, True,  "EST"),
    ("D4", "Dr. Diaz",   "Pediatrics",      "Athena", 12,  8, False, "PST"),
    ("D5", "Dr. Evans",  "Cardiology",      "Epic",   24, 20, True,  "EST"),
    ("D6", "Dr. Fisher", "Family Medicine", "Cerner", 48,  7, False, "CST"),
]
# (mds_id, name, primary_spec, secondary_spec, primary_ehr, secondary_ehr, cap, pool)
DEMO_MDS = [
    ("M1", "Alex",   "Cardiology",   "Internal Medicine", "Epic",   "Cerner", 40, False),
    ("M2", "Bailey", "Neurology",    "Cardiology",        "Cerner", "Epic",   30, False),
    ("M3", "Casey",  "Orthopedics",  "Pediatrics",        "Epic",   "Athena", 30, False),
    ("M4", "Drew",   "Pediatrics",   "Family Medicine",   "Athena", "Cerner", 25, False),
    ("M5", "Finley", "Primary Care", "All",               "Epic",   "All",    30, True),   # universal pool
]

DEFAULT_PROVIDER = {"timezone": "EST", "avg_notes_per_day": 12, "batch_sending": False}
AVG_REVIEW_MIN = 20
POOL_ID = "UNIVERSAL_POOL"
WATCHDOG_INTERVAL = 15          # seconds — the always-on background cycle

app = Flask(__name__)
CORS(app)
_lock = threading.RLock()

# ── Engine (retry so a cloud cold-start waits for MySQL to come up) ───────────
ENGINE = get_engine()
_last_err = None
for _attempt in range(20):
    try:
        with ENGINE.connect() as _c:
            _c.execute(text("SELECT 1"))
        _last_err = None
        break
    except Exception as e:  # noqa
        _last_err = e
        time.sleep(3)
if _last_err is not None:
    raise SystemExit(
        "\nERROR: cannot connect to MySQL after several tries.\n"
        "  Local: make sure MySQL is running and a `commure` database + user exist.\n"
        "  Cloud: set DB_HOST/DB_PORT/DB_USER/DB_PASS/DB_NAME (or attach a MySQL service\n"
        "         that provides MYSQLHOST/MYSQLUSER/... — those are mapped automatically).\n"
        f"  underlying error: {_last_err}\n"
    )

# ── DDL ───────────────────────────────────────────────────────────────────────
LIVE_DDL = [
    """CREATE TABLE IF NOT EXISTS demo_doctors (
        doctor_id VARCHAR(10) PRIMARY KEY, name VARCHAR(80),
        specialty VARCHAR(60), ehr_system VARCHAR(40), sla_tier INT,
        avg_notes_per_day INT, batch_sending TINYINT, timezone VARCHAR(8)
    )""",
    """CREATE TABLE IF NOT EXISTS demo_mds (
        mds_id VARCHAR(10) PRIMARY KEY, mds_name VARCHAR(80),
        primary_specialty VARCHAR(60), secondary_specialty VARCHAR(60),
        primary_ehr VARCHAR(40), secondary_ehr VARCHAR(40),
        capacity_notes_per_day INT, universal_pool TINYINT
    )""",
    """CREATE TABLE IF NOT EXISTS live_state (
        id TINYINT PRIMARY KEY, clock_offset DOUBLE NOT NULL DEFAULT 0, note_seq INT NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS live_notes (
        id                 VARCHAR(16) PRIMARY KEY,
        doctor_id          VARCHAR(10), doctor_name VARCHAR(80),
        specialty          VARCHAR(60), ehr_system VARCHAR(40), sla_tier INT,
        note_text          TEXT, submitted_at DOUBLE, sla_deadline DOUBLE,
        assigned_mds       VARCHAR(20),
        opened             TINYINT DEFAULT 0, completed TINYINT DEFAULT 0, paired TINYINT DEFAULT 0,
        level              VARCHAR(12) DEFAULT 'GREEN', score INT NULL, reason VARCHAR(120),
        bd_turnaround      INT NULL, bd_specialty INT NULL, bd_ehr INT NULL, bd_timezone INT NULL,
        bd_specialty_match VARCHAR(16), bd_ehr_match VARCHAR(16), bd_util_after DOUBLE NULL,
        prov_timezone      VARCHAR(8), prov_avg_notes INT, prov_batch TINYINT,
        completed_at       DOUBLE NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        KEY idx_assigned (assigned_mds), KEY idx_completed (completed)
    )""",
    """CREATE TABLE IF NOT EXISTS live_events (
        id INT AUTO_INCREMENT PRIMARY KEY, t DOUBLE, level INT, msg VARCHAR(255)
    )""",
    """CREATE TABLE IF NOT EXISTS quality_issues (
        id INT AUTO_INCREMENT PRIMARY KEY,
        raised_by_doctor_id VARCHAR(10), raised_by_name VARCHAR(80),
        mds_id VARCHAR(20), mds_name VARCHAR(80), note_id VARCHAR(16) NULL,
        issue_text TEXT, status VARCHAR(20) DEFAULT 'Open',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""",
]

UPSERT_NOTE = text("""
INSERT INTO live_notes
  (id, doctor_id, doctor_name, specialty, ehr_system, sla_tier, note_text, submitted_at, sla_deadline,
   assigned_mds, opened, completed, paired, level, score, reason,
   bd_turnaround, bd_specialty, bd_ehr, bd_timezone, bd_specialty_match, bd_ehr_match, bd_util_after,
   prov_timezone, prov_avg_notes, prov_batch, completed_at)
VALUES
  (:id, :doctor_id, :doctor_name, :specialty, :ehr_system, :sla_tier, :note_text, :submitted_at, :sla_deadline,
   :assigned_mds, :opened, :completed, :paired, :level, :score, :reason,
   :bd_turnaround, :bd_specialty, :bd_ehr, :bd_timezone, :bd_specialty_match, :bd_ehr_match, :bd_util_after,
   :prov_timezone, :prov_avg_notes, :prov_batch, :completed_at)
ON DUPLICATE KEY UPDATE
   assigned_mds=VALUES(assigned_mds), opened=VALUES(opened), completed=VALUES(completed),
   paired=VALUES(paired), level=VALUES(level), score=VALUES(score), reason=VALUES(reason),
   bd_turnaround=VALUES(bd_turnaround), bd_specialty=VALUES(bd_specialty),
   bd_ehr=VALUES(bd_ehr), bd_timezone=VALUES(bd_timezone),
   bd_specialty_match=VALUES(bd_specialty_match), bd_ehr_match=VALUES(bd_ehr_match),
   bd_util_after=VALUES(bd_util_after), completed_at=VALUES(completed_at)
""")


def _init_db():
    with ENGINE.begin() as conn:
        for ddl in LIVE_DDL:
            conn.execute(text(ddl))
        for d in DEMO_DOCTORS:
            conn.execute(text(
                "INSERT IGNORE INTO demo_doctors "
                "(doctor_id, name, specialty, ehr_system, sla_tier, avg_notes_per_day, batch_sending, timezone) "
                "VALUES (:id,:name,:spec,:ehr,:sla,:cap,:batch,:tz)"),
                dict(id=d[0], name=d[1], spec=d[2], ehr=d[3], sla=d[4], cap=d[5], batch=int(d[6]), tz=d[7]))
        for m in DEMO_MDS:
            conn.execute(text(
                "INSERT IGNORE INTO demo_mds "
                "(mds_id, mds_name, primary_specialty, secondary_specialty, primary_ehr, secondary_ehr, "
                "capacity_notes_per_day, universal_pool) "
                "VALUES (:id,:name,:ps,:ss,:pe,:se,:cap,:pool)"),
                dict(id=m[0], name=m[1], ps=m[2], ss=m[3], pe=m[4], se=m[5], cap=m[6], pool=int(m[7])))
        conn.execute(text("INSERT IGNORE INTO live_state (id, clock_offset, note_seq) VALUES (1, 0, 0)"))


def _load_roster():
    df = pd.read_sql(text("SELECT * FROM demo_mds"), ENGINE)
    return [MDS(
        mds_id=r.mds_id, mds_name=r.mds_name,
        specialty=r.primary_specialty, ehr_system=r.primary_ehr,
        capacity_notes_per_day=int(r.capacity_notes_per_day),
        secondary_specialty=str(r.secondary_specialty or ""),
        secondary_ehr=str(r.secondary_ehr or ""),
        universal_pool=bool(r.universal_pool), timezone="EST",
    ) for r in df.itertuples()]


def _load_doctors():
    df = pd.read_sql(text("SELECT * FROM demo_doctors ORDER BY doctor_id"), ENGINE)
    docs = []
    for r in df.itertuples():
        docs.append({
            "doctor_id": r.doctor_id, "name": r.name, "specialty": r.specialty,
            "ehr_system": r.ehr_system, "sla_tier": int(r.sla_tier),
            "avg_notes_per_day": int(r.avg_notes_per_day),
            "batch_sending": bool(r.batch_sending), "timezone": r.timezone,
        })
    return docs


_init_db()
ROSTER = _load_roster()
MDS_BY_ID = {m.mds_id: m for m in ROSTER}
REGULAR = [m for m in ROSTER if not m.universal_pool]
POOL = [m for m in ROSTER if m.universal_pool]
DOCTORS = _load_doctors()
DOCTORS_BY_ID = {d["doctor_id"]: d for d in DOCTORS}
SPECIALTIES = sorted({m.specialty for m in ROSTER} | {d["specialty"] for d in DOCTORS})
EHR_SYSTEMS = sorted({m.ehr_system for m in ROSTER} | {d["ehr_system"] for d in DOCTORS})


def _reload_roster():
    """Re-read the MDS roster from demo_mds and rebuild the derived globals
    (used after an MDS is added at runtime)."""
    global ROSTER, MDS_BY_ID, REGULAR, POOL, SPECIALTIES, EHR_SYSTEMS
    ROSTER = _load_roster()
    MDS_BY_ID = {m.mds_id: m for m in ROSTER}
    REGULAR = [m for m in ROSTER if not m.universal_pool]
    POOL = [m for m in ROSTER if m.universal_pool]
    SPECIALTIES = sorted({m.specialty for m in ROSTER} | {d["specialty"] for d in DOCTORS})
    EHR_SYSTEMS = sorted({m.ehr_system for m in ROSTER} | {d["ehr_system"] for d in DOCTORS})


STATE = {"notes": {}, "mds_load": {}, "clock_offset": 0.0, "events": [], "_new_events": [], "note_seq": 0}


def _now():
    """Effective sim clock: real wall-clock time plus any manual offset."""
    return time.time() + STATE["clock_offset"]


# ── State load / flush ────────────────────────────────────────────────────────
def _derive_load(notes):
    load = {m.mds_id: 0 for m in ROSTER}
    for n in notes.values():
        if not n["completed"] and n["assigned_mds"] in load:
            load[n["assigned_mds"]] += 1
    return load


def _row_to_note(r):
    prov = Provider(
        provider_id=r["doctor_id"] or "P-FORM", provider_name=r["doctor_name"] or "Form submission",
        specialty=r["specialty"], ehr_system=r["ehr_system"],
        turnaround_hours=int(r["sla_tier"]), batch_sending=bool(r["prov_batch"]),
        avg_notes_per_day=int(r["prov_avg_notes"]), timezone=r["prov_timezone"] or "EST",
    )
    bd = None
    if r["score"] is not None:
        bd = {"turnaround": r["bd_turnaround"], "specialty": r["bd_specialty"], "ehr": r["bd_ehr"],
              "timezone": r["bd_timezone"], "specialty_match": r["bd_specialty_match"],
              "ehr_match": r["bd_ehr_match"], "util_after": r["bd_util_after"]}
    return {
        "id": r["id"], "_provider": prov, "doctor_id": r["doctor_id"], "doctor_name": r["doctor_name"],
        "note_text": r["note_text"] or "", "submitted_at": float(r["submitted_at"]),
        "sla_deadline": float(r["sla_deadline"]), "assigned_mds": r["assigned_mds"],
        "opened": bool(r["opened"]), "completed": bool(r["completed"]), "paired": bool(r["paired"]),
        "level": r["level"], "score": r["score"], "reason": r["reason"],
        "score_breakdown": bd, "completed_at": r["completed_at"],
    }


def _note_to_params(n):
    bd = n.get("score_breakdown") or {}
    p = n["_provider"]
    return {
        "id": n["id"], "doctor_id": n.get("doctor_id"), "doctor_name": n.get("doctor_name"),
        "specialty": p.specialty, "ehr_system": p.ehr_system, "sla_tier": p.turnaround_hours,
        "note_text": n["note_text"], "submitted_at": n["submitted_at"], "sla_deadline": n["sla_deadline"],
        "assigned_mds": n["assigned_mds"], "opened": int(n["opened"]), "completed": int(n["completed"]),
        "paired": int(n.get("paired", False)), "level": n["level"], "score": n.get("score"),
        "reason": n.get("reason"), "bd_turnaround": bd.get("turnaround"), "bd_specialty": bd.get("specialty"),
        "bd_ehr": bd.get("ehr"), "bd_timezone": bd.get("timezone"),
        "bd_specialty_match": bd.get("specialty_match"), "bd_ehr_match": bd.get("ehr_match"),
        "bd_util_after": bd.get("util_after"), "prov_timezone": p.timezone,
        "prov_avg_notes": p.avg_notes_per_day, "prov_batch": int(p.batch_sending),
        "completed_at": n.get("completed_at"),
    }


def _load_state(conn):
    row = conn.execute(text("SELECT clock_offset, note_seq FROM live_state WHERE id=1")).fetchone()
    if row is None:
        conn.execute(text("INSERT INTO live_state (id, clock_offset, note_seq) VALUES (1, 0, 0)"))
        STATE["clock_offset"], STATE["note_seq"] = 0.0, 0
    else:
        STATE["clock_offset"], STATE["note_seq"] = float(row[0]), int(row[1])
    notes = {r["id"]: _row_to_note(r) for r in conn.execute(text("SELECT * FROM live_notes")).mappings()}
    STATE["notes"] = notes
    STATE["mds_load"] = _derive_load(notes)
    evs = conn.execute(text("SELECT t, level, msg FROM live_events ORDER BY id DESC LIMIT 200")).fetchall()
    STATE["events"] = [{"t": float(e[0]), "level": int(e[1]), "msg": e[2]} for e in reversed(evs)]
    STATE["_new_events"] = []


def _flush_state(conn):
    notes = list(STATE["notes"].values())
    if notes:
        conn.execute(UPSERT_NOTE, [_note_to_params(n) for n in notes])
    for e in STATE["_new_events"]:
        conn.execute(text("INSERT INTO live_events (t, level, msg) VALUES (:t, :level, :msg)"), e)
    conn.execute(text("UPDATE live_state SET clock_offset=:o, note_seq=:s WHERE id=1"),
                 {"o": STATE["clock_offset"], "s": STATE["note_seq"]})


@contextmanager
def db_session():
    with _lock:
        with ENGINE.begin() as conn:
            _load_state(conn)
            yield conn
            _flush_state(conn)


def _log(level, msg):
    ev = {"t": _now(), "level": level, "msg": msg}
    STATE["events"].append(ev)
    STATE["_new_events"].append(ev)


# ── Time / urgency ────────────────────────────────────────────────────────────
def _minutes_left(note):
    return (note["sla_deadline"] - _now()) / 60.0


def _urgency(minutes_left):
    if minutes_left <= 60:
        return "CRITICAL"
    if minutes_left <= 120:
        return "RED"
    if minutes_left <= 240:
        return "AMBER"
    return "GREEN"


def _active_for(mds_id):
    ns = [n for n in STATE["notes"].values() if n["assigned_mds"] == mds_id and not n["completed"]]
    return sorted(ns, key=_minutes_left)


def _live_mds(mds_id):
    base = MDS_BY_ID[mds_id]
    load = STATE["mds_load"].get(mds_id, 0)
    cap = base.capacity_notes_per_day
    util = load / cap if cap else 1.0
    if load == 0:
        status = MdsStatus.IDLE
    elif util < 0.60:
        status = MdsStatus.JUST_FINISHED
    elif util < 0.85:
        status = MdsStatus.ABOUT_TO_FINISH
    else:
        status = MdsStatus.MID_CHART
    active = _active_for(mds_id)
    reds = sum(1 for n in active if _urgency(_minutes_left(n)) in ("RED", "CRITICAL"))
    ambers = sum(1 for n in active if _urgency(_minutes_left(n)) == "AMBER")
    return MDS(
        mds_id=base.mds_id, mds_name=base.mds_name, specialty=base.specialty, ehr_system=base.ehr_system,
        capacity_notes_per_day=cap, current_notes=load, secondary_specialty=base.secondary_specialty,
        secondary_ehr=base.secondary_ehr, universal_pool=base.universal_pool, timezone=base.timezone,
        status=status, red_count=reds, amber_count=ambers,
    )


def _provider_from(payload):
    """specialty / EHR / SLA come from the (editable) form; capacity / batch / tz
    come from the selected doctor's backend record (looked up by doctor_id)."""
    doc = DOCTORS_BY_ID.get(payload.get("doctor_id"))
    return Provider(
        provider_id=payload.get("doctor_id", "P-FORM"),
        provider_name=(doc["name"] if doc else payload.get("doctor_name", "Form submission")),
        specialty=payload["specialty"], ehr_system=payload["ehr_system"],
        turnaround_hours=int(payload["sla_tier"]),
        batch_sending=bool(doc["batch_sending"] if doc else DEFAULT_PROVIDER["batch_sending"]),
        avg_notes_per_day=int(doc["avg_notes_per_day"] if doc else DEFAULT_PROVIDER["avg_notes_per_day"]),
        timezone=(doc["timezone"] if doc else DEFAULT_PROVIDER["timezone"]),
    )


def _projected_finish_epoch(note):
    mds_id = note["assigned_mds"]
    if mds_id == POOL_ID:
        return _now() + AVG_REVIEW_MIN * 60
    queue = _active_for(mds_id)
    position = queue.index(note) if note in queue else 0
    busy_min = estimate_projected_finish(_live_mds(mds_id))
    return _now() + busy_min * 60 + (position + 1) * AVG_REVIEW_MIN * 60


# ── Routing ───────────────────────────────────────────────────────────────────
def _route(provider, burst=None):
    """Pure Match Score 1. A note (single or part of a batch) goes to the
    highest-scoring QUALIFIED MDS (real specialty match); it overflows to a
    non-specialist only when no qualified MDS clears the SLA gate. No batch
    penalty — batches route exactly like singles (`burst` kept only for the
    call signature)."""
    scored = []
    for base in REGULAR:
        result = match_score_1(provider, _live_mds(base.mds_id))
        if result.score < 0:
            continue                       # failed the SLA gate
        scored.append((base, result))
    if scored:
        qualified = [(b, r) for b, r in scored if r.specialty_pts > 0]
        pool = qualified if qualified else scored
        top = max(r.score for _, r in pool)
        # Provider capacity (a backend input) breaks exact ties only.
        best_base, best_result = min(
            ((b, r) for b, r in pool if r.score == top),
            key=lambda x: (STATE["mds_load"][x[0].mds_id] + provider.avg_notes_per_day)
                          / x[0].capacity_notes_per_day,
        )
        return best_base.mds_id, best_result
    if POOL:
        pick = min(POOL, key=lambda m: STATE["mds_load"][m.mds_id] / m.capacity_notes_per_day)
        result = match_score_1(provider, _live_mds(pick.mds_id))
        result.reason = "Universal Pool (no qualified MDS)"
        return pick.mds_id, result
    return POOL_ID, None


def _assign(note, mds_id, reason):
    old = note.get("assigned_mds")
    if old and old in STATE["mds_load"]:
        STATE["mds_load"][old] = max(0, STATE["mds_load"][old] - 1)
    note["assigned_mds"] = mds_id
    if mds_id in STATE["mds_load"]:
        STATE["mds_load"][mds_id] += 1


def _submit(provider, note_text, submitted, doctor_id=None, burst=None):
    STATE["note_seq"] += 1
    note = {
        "id": f"N{STATE['note_seq']:04d}", "_provider": provider,
        "doctor_id": doctor_id, "doctor_name": provider.provider_name,
        "note_text": note_text, "submitted_at": submitted,
        "sla_deadline": submitted + provider.turnaround_hours * 3600,
        "assigned_mds": None, "opened": False, "completed": False, "paired": False,
        "level": "GREEN", "score": None, "reason": None, "score_breakdown": None, "completed_at": None,
    }
    mds_id, result = _route(provider, burst)
    _assign(note, mds_id, "Match Score 1 routing")
    if burst is not None:
        burst.append(mds_id)
    if result is not None:
        note["score"] = result.score
        note["reason"] = result.reason
        note["score_breakdown"] = {
            "turnaround": result.turnaround_pts, "specialty": result.specialty_pts,
            "ehr": result.ehr_pts, "timezone": result.timezone_pts,
            "specialty_match": result.specialty_match, "ehr_match": result.ehr_match,
            "util_after": round(result.util_after, 3),
        }
    STATE["notes"][note["id"]] = note
    _log(3 if mds_id == POOL_ID else 1,
         f"{note['id']} ({provider.provider_name}) routed -> {mds_id} "
         f"(score {note.get('score', '-')})")
    return note


# ── Watchdog ──────────────────────────────────────────────────────────────────
def _reassign(note, rescuer_id, reason):
    if rescuer_id == POOL_ID or rescuer_id not in MDS_BY_ID:
        _assign(note, POOL_ID, reason + " -> Universal Pool")
        _log(3, f"{note['id']} -> Universal Pool ({reason})")
    else:
        _assign(note, rescuer_id, reason)
        _log(2, f"{note['id']} reassigned -> {rescuer_id} ({reason})")


def _watchdog_note(note):
    if note["completed"]:
        return
    ml = _minutes_left(note)
    prev = note["level"]
    note["level"] = _urgency(ml)
    on_track = _projected_finish_epoch(note) <= note["sla_deadline"]

    # Notify (Level 2) the first time a note enters RED/CRITICAL.
    if note["level"] in ("RED", "CRITICAL") and prev not in ("RED", "CRITICAL"):
        _log(2, f"ALERT {note['id']} -> {note['level']} on {note['assigned_mds']} "
                f"({ml:.0f} min left) — MDS notified")

    if note["assigned_mds"] == POOL_ID:
        return

    provider = note["_provider"]
    current = note["assigned_mds"]

    # Mutually-exclusive bands, cascaded exactly as the flowchart: T-120→T-60→T-45→T-25.
    if ml <= 25:                                            # T-25 — on track?
        if not on_track:
            note["paired"] = True
            _log(3, f"{note['id']} T-25 not on track -> pair protocol "
                    f"(owner keeps clinical + sign-off, pool helper takes codes/formatting)")
        return
    if 25 < ml <= 45:                                      # T-45 — still not opened?
        if not note["opened"]:
            _assign(note, POOL_ID, "T-45 auto-move to Universal Pool")
            _log(3, f"{note['id']} T-45 unopened -> Universal Pool (guaranteed start)")
        return
    if 45 < ml <= 60:                                      # T-60 — critical: opened?
        if note["opened"]:
            return
        snap = _live_mds(current)
        cap = SLA_CAPS.get(provider.turnaround_hours, 0.85)
        if snap.red_count == 0 and (snap.current_notes / snap.capacity_notes_per_day) <= cap:
            _log(2, f"{note['id']} T-60 push -> {current} accepts, pinned first")
            return
        rescuer = find_rescuer(provider, [_live_mds(m.mds_id) for m in ROSTER],
                               minutes_remaining=int(ml), current_mds_id=current)
        _reassign(note, rescuer, "T-60 rescue (Match Score 2)")
        return
    if 60 < ml <= 120:                                    # T-120 — 3-reds rule
        active = _active_for(current)
        reds = [n for n in active if _urgency(_minutes_left(n)) in ("RED", "CRITICAL")]
        if len(reds) >= 3:
            release = min(reds, key=_minutes_left)
            rescuer = find_rescuer(release["_provider"], [_live_mds(m.mds_id) for m in ROSTER],
                                   minutes_remaining=int(_minutes_left(release)), current_mds_id=current)
            _log(2, f"{current} holds {len(reds)} reds -> releasing {release['id']}")
            _reassign(release, rescuer, "T-120 3-reds release (Match Score 2)")


def _run_watchdog_cycle():
    for note in sorted(STATE["notes"].values(), key=_minutes_left):
        _watchdog_note(note)


def _watchdog_loop():
    """Always-on background watchdog — runs the ladder every WATCHDOG_INTERVAL s."""
    while True:
        time.sleep(WATCHDOG_INTERVAL)
        try:
            with db_session():
                _run_watchdog_cycle()
        except Exception as ex:  # noqa
            print("watchdog loop error:", ex)


# ── Serialization ─────────────────────────────────────────────────────────────
def _note_view(note):
    ml = _minutes_left(note)
    pf = _projected_finish_epoch(note)
    return {
        "id": note["id"], "doctor_id": note.get("doctor_id"), "doctor_name": note.get("doctor_name"),
        "specialty": note["_provider"].specialty, "ehr_system": note["_provider"].ehr_system,
        "sla_tier": note["_provider"].turnaround_hours, "note_text": note["note_text"],
        "submitted_at": note["submitted_at"], "sla_deadline": note["sla_deadline"],
        "minutes_left": round(ml, 1), "level": _urgency(ml), "assigned_mds": note["assigned_mds"],
        "opened": note["opened"], "paired": note.get("paired", False), "completed": note["completed"],
        "score": note.get("score"), "score_breakdown": note.get("score_breakdown"),
        "reason": note.get("reason"), "projected_finish": pf, "on_track": pf <= note["sla_deadline"],
        "provider_backend": {"timezone": note["_provider"].timezone,
                             "avg_notes_per_day": note["_provider"].avg_notes_per_day,
                             "batch_sending": note["_provider"].batch_sending},
    }


def _queues_view():
    active_ids = {n["assigned_mds"] for n in STATE["notes"].values() if not n["completed"]}
    queues = []
    for mds_id in sorted(active_ids - {POOL_ID}):
        base = MDS_BY_ID[mds_id]
        cap = base.capacity_notes_per_day
        load = STATE["mds_load"][mds_id]
        snap = _live_mds(mds_id)
        util = load / cap if cap else 0
        if load == 0:
            status = "Idle"
        elif snap.red_count > 0:
            status = "Firefighting"
        elif util >= 0.85:
            status = "At capacity"
        elif util >= 0.60:
            status = "Busy"
        else:
            status = "Available"
        queues.append({
            "mds_id": mds_id, "mds_name": base.mds_name, "specialty": base.specialty,
            "ehr_system": base.ehr_system, "secondary_specialty": base.secondary_specialty,
            "secondary_ehr": base.secondary_ehr, "capacity": cap, "load": load,
            "utilization": round(util, 3), "status": status,
            "red_count": snap.red_count, "amber_count": snap.amber_count,
            "notes": [_note_view(n) for n in _active_for(mds_id)],
        })
    queues.sort(key=lambda q: q["utilization"], reverse=True)
    pool_notes = [_note_view(n) for n in _active_for(POOL_ID)]
    completed = [_note_view(n) for n in STATE["notes"].values() if n["completed"]]
    counts = {"GREEN": 0, "AMBER": 0, "RED": 0, "CRITICAL": 0}
    for n in STATE["notes"].values():
        if not n["completed"]:
            counts[_urgency(_minutes_left(n))] += 1
    return {
        "clock": _now(), "clock_offset": STATE["clock_offset"], "server_now": time.time(),
        "queues": queues, "pool": {"mds_id": POOL_ID, "notes": pool_notes}, "completed": completed,
        "counts": counts, "active_total": sum(counts.values()), "events": STATE["events"][-40:],
        "watchdog_interval": WATCHDOG_INTERVAL,
    }


# ── Endpoints ─────────────────────────────────────────────────────────────────
@app.get("/api/health")
def health():
    return jsonify(status="ok", roster=len(ROSTER), pool=len(POOL), doctors=len(DOCTORS), db="mysql")


@app.get("/api/meta")
def meta():
    with db_session():
        return jsonify(doctors=DOCTORS, specialties=SPECIALTIES, ehr_systems=EHR_SYSTEMS,
                       sla_tiers=[12, 24, 48], provider_defaults=DEFAULT_PROVIDER,
                       mds=[{"mds_id": m.mds_id, "mds_name": m.mds_name, "specialty": m.specialty,
                             "ehr_system": m.ehr_system} for m in ROSTER],
                       roster_size=len(ROSTER), pool_size=len(POOL),
                       watchdog_interval=WATCHDOG_INTERVAL, clock=_now(), clock_offset=STATE["clock_offset"])


@app.post("/api/notes")
def submit_note():
    data = request.get_json(force=True)
    for f in ("specialty", "ehr_system", "sla_tier"):
        if not data.get(f):
            return jsonify(error=f"Missing required field: {f}"), 400
    count = max(1, min(int(data.get("batch_count", 1) or 1), 50))
    with db_session():
        provider = _provider_from(data)
        submitted = float(data.get("submitted_at") or _now())   # automatic timestamp
        base_text = data.get("note_text", "")
        if count == 1:
            note = _submit(provider, base_text, submitted, doctor_id=data.get("doctor_id"))
            return jsonify(note=_note_view(note), queues=_queues_view())
        # Batch: split the burst across qualified MDS (batch smoothing).
        burst, notes = [], []
        for i in range(count):
            nt = f"{base_text} [{i + 1}/{count}]" if base_text else f"Batch note {i + 1}/{count}"
            notes.append(_submit(provider, nt, submitted, doctor_id=data.get("doctor_id"), burst=burst))
        _log(1, f"Batch of {count} from {provider.provider_name} routed by Match Score 1 "
                f"(landed on {len(set(burst))} MDS)")
        return jsonify(notes=[_note_view(n) for n in notes], batch=count,
                       spread=len(set(burst)), queues=_queues_view())


@app.get("/api/queues")
def queues():
    with db_session():
        return jsonify(_queues_view())


@app.post("/api/notes/<nid>/open")
def open_note(nid):
    with db_session():
        n = STATE["notes"].get(nid)
        if not n:
            return jsonify(error="No such note"), 404
        n["opened"] = True
        _log(1, f"{nid} started by {n['assigned_mds']}")
        return jsonify(note=_note_view(n), queues=_queues_view())


@app.post("/api/notes/<nid>/complete")
def complete_note(nid):
    with db_session():
        n = STATE["notes"].get(nid)
        if not n:
            return jsonify(error="No such note"), 404
        if not n["completed"]:
            mds_id = n["assigned_mds"]
            if mds_id in STATE["mds_load"]:
                STATE["mds_load"][mds_id] = max(0, STATE["mds_load"][mds_id] - 1)
            n["completed"] = True
            n["completed_at"] = _now()
            _log(1, f"{nid} finished on {mds_id} -> freed a slot, queue updated")
        return jsonify(note=_note_view(n), queues=_queues_view())


@app.post("/api/watchdog/tick")
def watchdog_tick():
    with db_session():
        _run_watchdog_cycle()
        return jsonify(queues=_queues_view())


@app.post("/api/clock/advance")
def clock_advance():
    minutes = float((request.get_json(silent=True) or {}).get("minutes", 5))
    with db_session():
        STATE["clock_offset"] += minutes * 60
        _run_watchdog_cycle()          # react immediately to the jump
        return jsonify(clock=_now(), clock_offset=STATE["clock_offset"], queues=_queues_view())


@app.post("/api/seed")
def seed():
    samples = [
        {"doctor_id": "D1"}, {"doctor_id": "D2"}, {"doctor_id": "D3"},
        {"doctor_id": "D4"}, {"doctor_id": "D5"}, {"doctor_id": "D6"},
    ]
    with db_session():
        for s in samples:
            doc = DOCTORS_BY_ID[s["doctor_id"]]
            payload = {"doctor_id": doc["doctor_id"], "specialty": doc["specialty"],
                       "ehr_system": doc["ehr_system"], "sla_tier": doc["sla_tier"]}
            _submit(_provider_from(payload), f"Sample note from {doc['name']}", _now(),
                    doctor_id=doc["doctor_id"])
        return jsonify(queues=_queues_view())


@app.post("/api/reset")
def reset():
    with _lock:
        with ENGINE.begin() as conn:
            conn.execute(text("DELETE FROM live_notes"))
            conn.execute(text("DELETE FROM live_events"))
            conn.execute(text("UPDATE live_state SET clock_offset=0, note_seq=0 WHERE id=1"))
            _load_state(conn)
            _log(1, "State reset")
            _flush_state(conn)
            return jsonify(_queues_view())


@app.post("/api/doctors")
def add_doctor():
    """Add a provider manually. Fields match the demo_doctors table exactly."""
    d = request.get_json(force=True)
    for fld in ("name", "specialty", "ehr_system", "sla_tier"):
        if not d.get(fld):
            return jsonify(error=f"Missing required field: {fld}"), 400
    global DOCTORS, DOCTORS_BY_ID, SPECIALTIES, EHR_SYSTEMS
    with _lock:
        with ENGINE.begin() as conn:
            row = conn.execute(text(
                "SELECT doctor_id FROM demo_doctors "
                "ORDER BY CAST(SUBSTRING(doctor_id, 2) AS UNSIGNED) DESC LIMIT 1")).fetchone()
            nextn = (int(row[0][1:]) + 1) if row else 1
            did = f"D{nextn}"
            conn.execute(text(
                "INSERT INTO demo_doctors "
                "(doctor_id, name, specialty, ehr_system, sla_tier, avg_notes_per_day, batch_sending, timezone) "
                "VALUES (:id,:name,:spec,:ehr,:sla,:cap,:batch,:tz)"),
                dict(id=did, name=d["name"], spec=d["specialty"], ehr=d["ehr_system"],
                     sla=int(d["sla_tier"]),
                     cap=int(d.get("avg_notes_per_day", DEFAULT_PROVIDER["avg_notes_per_day"])),
                     batch=int(bool(d.get("batch_sending", False))),
                     tz=d.get("timezone", DEFAULT_PROVIDER["timezone"])))
        DOCTORS = _load_doctors()
        DOCTORS_BY_ID = {x["doctor_id"]: x for x in DOCTORS}
        SPECIALTIES = sorted({m.specialty for m in ROSTER} | {x["specialty"] for x in DOCTORS})
        EHR_SYSTEMS = sorted({m.ehr_system for m in ROSTER} | {x["ehr_system"] for x in DOCTORS})
        return jsonify(doctor=DOCTORS_BY_ID[did], doctors=DOCTORS,
                       specialties=SPECIALTIES, ehr_systems=EHR_SYSTEMS)


@app.post("/api/mds")
def add_mds():
    """Add an MDS manually. Fields match the demo_mds table exactly.
    The seed still loads on boot; this is an optional addition on top."""
    d = request.get_json(force=True)
    for fld in ("mds_name", "primary_specialty", "primary_ehr", "capacity_notes_per_day"):
        if not d.get(fld):
            return jsonify(error=f"Missing required field: {fld}"), 400
    with _lock:
        with ENGINE.begin() as conn:
            row = conn.execute(text(
                "SELECT mds_id FROM demo_mds "
                "ORDER BY CAST(SUBSTRING(mds_id, 2) AS UNSIGNED) DESC LIMIT 1")).fetchone()
            nextn = (int(row[0][1:]) + 1) if row else 1
            mid = f"M{nextn}"
            conn.execute(text(
                "INSERT INTO demo_mds "
                "(mds_id, mds_name, primary_specialty, secondary_specialty, primary_ehr, secondary_ehr, "
                "capacity_notes_per_day, universal_pool) "
                "VALUES (:id,:name,:ps,:ss,:pe,:se,:cap,:pool)"),
                dict(id=mid, name=d["mds_name"], ps=d["primary_specialty"],
                     ss=(d.get("secondary_specialty") or ""), pe=d["primary_ehr"],
                     se=(d.get("secondary_ehr") or ""), cap=int(d["capacity_notes_per_day"]),
                     pool=int(bool(d.get("universal_pool", False)))))
        _reload_roster()
        return jsonify(created=mid, specialties=SPECIALTIES, ehr_systems=EHR_SYSTEMS,
                       mds=[{"mds_id": m.mds_id, "mds_name": m.mds_name, "specialty": m.specialty,
                             "ehr_system": m.ehr_system} for m in ROSTER])


@app.post("/api/quality-issues")
def add_quality_issue():
    """A provider flags a quality problem on an MDS's work."""
    d = request.get_json(force=True)
    if not d.get("mds_id") or not (d.get("issue_text") or "").strip():
        return jsonify(error="mds_id and issue_text are required"), 400
    raiser = DOCTORS_BY_ID.get(d.get("doctor_id"))
    mds = MDS_BY_ID.get(d.get("mds_id"))
    with ENGINE.begin() as conn:
        conn.execute(text(
            "INSERT INTO quality_issues "
            "(raised_by_doctor_id, raised_by_name, mds_id, mds_name, note_id, issue_text) "
            "VALUES (:rid,:rname,:mid,:mname,:nid,:txt)"),
            dict(rid=d.get("doctor_id"), rname=(raiser["name"] if raiser else d.get("doctor_name", "")),
                 mid=d["mds_id"], mname=(mds.mds_name if mds else d.get("mds_name", "")),
                 nid=(d.get("note_id") or None), txt=d["issue_text"].strip()))
    return jsonify(ok=True)


@app.get("/api/quality-issues")
def list_quality_issues():
    with ENGINE.begin() as conn:
        rows = conn.execute(text(
            "SELECT id, raised_by_name, mds_id, mds_name, note_id, issue_text, status, "
            "UNIX_TIMESTAMP(created_at) AS ts FROM quality_issues ORDER BY id DESC LIMIT 50")).mappings().all()
    return jsonify(issues=[dict(r) for r in rows])


@app.get("/api/metrics")
def metrics():
    """Live dashboard feed — current condition, speed, and quality per MDS,
    computed from the real live_notes / live_events tables. No schema changes."""
    with db_session() as conn:
        now = _now()
        notes = list(STATE["notes"].values())
        active = [n for n in notes if not n["completed"]]
        completed = [n for n in notes if n["completed"]]

        def review_min(n):
            if n.get("completed_at"):
                return max(0.0, (n["completed_at"] - n["submitted_at"]) / 60.0)
            return None
        team_revs = [review_min(n) for n in completed if review_min(n) is not None]
        team_avg = (sum(team_revs) / len(team_revs)) if team_revs else 0.0

        ev = conn.execute(text("SELECT level, msg FROM live_events")).fetchall()
        ev = [(int(l), m or "") for l, m in ev]

        # provider-raised quality issues, counted per MDS
        qi_rows = conn.execute(text(
            "SELECT mds_id, COUNT(*) c FROM quality_issues GROUP BY mds_id")).fetchall()
        qi_by_mds = {r[0]: int(r[1]) for r in qi_rows}
        qi_total = sum(qi_by_mds.values())

        # elapsed hours (for throughput), from earliest submit to now
        first_sub = min([n["submitted_at"] for n in notes], default=now)
        hours = max((now - first_sub) / 3600.0, 0.25)

        rows = []
        for base in ROSTER:
            mid = base.mds_id
            act = _active_for(mid)
            comp = [n for n in completed if n["assigned_mds"] == mid]
            load = STATE["mds_load"].get(mid, 0)
            cap = base.capacity_notes_per_day
            util = load / cap if cap else 0
            g = a = r = c = inprog = 0
            for n in act:
                lv = _urgency(_minutes_left(n))
                g += lv == "GREEN"; a += lv == "AMBER"; r += lv == "RED"; c += lv == "CRITICAL"
                inprog += 1 if n["opened"] else 0
            reds = r + c
            revs = [review_min(n) for n in comp if review_min(n) is not None]
            avg_rev = round(sum(revs) / len(revs), 1) if revs else 0
            thru = round(len(comp) / hours, 1)
            vs = round((avg_rev / team_avg), 2) if (team_avg and avg_rev) else 1.0
            alln = act + comp
            miss = sum(1 for n in alln if (n["completed"] and n.get("completed_at") and n["completed_at"] > n["sla_deadline"])
                       or (not n["completed"] and now > n["sla_deadline"]))
            slamiss = round(100 * miss / len(alln), 1) if alln else 0
            # event-derived, attributed to this MDS by id in the message
            t60 = sum(1 for _l, m in ev if mid in m and ("T-60" in m or "CRITICAL" in m))
            reassign_n = sum(1 for _l, m in ev if ("-> " + mid) in m and ("reassign" in m or "rescue" in m or "release" in m))
            touched = len(alln) + reassign_n
            reassign = round(100 * reassign_n / touched, 1) if touched else 0
            rework = reassign  # proxy: work that had to be moved/redone
            status = ("Idle (pool)" if base.universal_pool and load == 0 else
                      "Idle" if load == 0 else "Firefighting" if reds > 0 else
                      "At capacity" if util >= 0.85 else "Busy" if util >= 0.60 else "Available")
            rows.append({
                "id": mid, "name": base.mds_name, "spec": base.specialty,
                "spec2": base.secondary_specialty or "", "ehr": base.ehr_system,
                "ehr2": base.secondary_ehr or "", "cap": cap,
                "sp": {"min": avg_rev, "thru": thru, "ttfo": 0, "vs": vs},
                "ql": {"rework": rework, "reassign": reassign, "slamiss": slamiss, "t60": t60,
                       "issues": qi_by_mds.get(mid, 0)},
                "lv": {"load": load, "green": g, "amber": a, "red": r, "crit": c,
                       "inprog": inprog, "status": status},
            })

        pool_load = STATE["mds_load"].get(next((m.mds_id for m in POOL), ""), 0) \
            + sum(1 for n in active if n["assigned_mds"] == POOL_ID)
        return jsonify(clock=now, clock_offset=STATE["clock_offset"],
                       pool_load=pool_load, done=len(completed), issues_total=qi_total, mds=rows)


# ── Serve the built frontends (single public URL: / = app, /dashboard = board) ─
@app.get("/")
def _index():
    if os.path.isfile(os.path.join(FRONTEND_DIR, "index.html")):
        return send_from_directory(FRONTEND_DIR, "index.html")
    return jsonify(status="ok", note="API is up. Build matcher/dist to serve the app here."), 200


@app.get("/dashboard")
def _dashboard():
    if os.path.isfile(DASHBOARD_FILE):
        return send_file(DASHBOARD_FILE)
    return jsonify(error="queue_dashboard.html not found"), 404


@app.get("/<path:path>")
def _static(path):
    if path.startswith("api/"):
        return jsonify(error="not found"), 404
    full = os.path.join(FRONTEND_DIR, path)
    if os.path.isfile(full):
        return send_from_directory(FRONTEND_DIR, path)
    if os.path.isfile(os.path.join(FRONTEND_DIR, "index.html")):
        return send_from_directory(FRONTEND_DIR, "index.html")   # SPA fallback
    return jsonify(error="not found"), 404


# Start the always-on watchdog at import time so it runs under gunicorn too.
_watchdog_started = False


def _start_watchdog_once():
    global _watchdog_started
    if not _watchdog_started:
        _watchdog_started = True
        threading.Thread(target=_watchdog_loop, daemon=True).start()


_start_watchdog_once()


if __name__ == "__main__":
    print(f"Loaded {len(DOCTORS)} doctors + {len(ROSTER)} MDS ({len(POOL)} pool) from MySQL.")
    print(f"Always-on watchdog every {WATCHDOG_INTERVAL}s. Live queue on http://localhost:5002")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5002)), threaded=True)
