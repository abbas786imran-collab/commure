# Live Queue & Watchdog (MySQL-backed)

Notes come in through a small form, the backend routes each with Match Score 1,
they queue per MDS ordered by time-remaining, and an **always-on** watchdog walks
them down AMBER → RED → CRITICAL with the T-120 → T-60 → T-45 → T-25 rescue chain.

## This build

- **Doctor dropdown** — 6 seeded doctors. Pick one and specialty / EHR / SLA
  auto-fill (still editable). The doctor's **capacity / timezone / batch** come
  from the backend and are used in routing (never entered on the form).
- **6 doctors + 5 MDS**, seeded into MySQL automatically on first run.
- **Automatic timestamp** — every note is stamped at submit; each row shows the
  **expiry time** and a **live countdown** that ticks every second.
- **Real-time clock** — the countdown advances on its own. The **+5m / +30m /
  +1h** buttons jump it forward so you can push notes into RED/CRITICAL fast.
- **Always-on watchdog** — a background thread runs the full ladder every 15s
  with no clicking. "Run watchdog now" forces an immediate cycle.
- **MDS actions + alerts** — each note has **Start** and **Mark done**; when a
  note turns RED/CRITICAL a banner + toast fire ("MDS notified").

## Run — this demo does NOT need `schema_load.sql`

It seeds its own `demo_doctors` / `demo_mds` tables, so all it needs is a MySQL
`commure` database and a user. If you can log into MySQL by any means, run:

```sql
CREATE DATABASE IF NOT EXISTS commure;
CREATE USER IF NOT EXISTS 'commure'@'localhost' IDENTIFIED BY 'commure';
GRANT ALL PRIVILEGES ON commure.* TO 'commure'@'localhost';
FLUSH PRIVILEGES;
```

**1. Backend** (creates + seeds all tables on first run)
```bash
cd Commure
python3 -m pip install -r requirements-livequeue.txt
python3 live_queue_server.py            # http://localhost:5002
```
It prints `Loaded 6 doctors + 5 MDS`. Connection env vars (defaults shown):
`DB_HOST=127.0.0.1 DB_PORT=3306 DB_USER=commure DB_PASS=commure DB_NAME=commure`.
If your login differs: `DB_USER=root DB_PASS=yourpw python3 live_queue_server.py`.

**2. Frontend**
```bash
cd Commure/matcher
npm install
npm run dev                             # http://localhost:5173
```
Open http://localhost:5173, stay on **Live Queue & Watchdog**.

## Try it
1. Pick a doctor → Route note. It lands under an MDS with its score and a live
   countdown to expiry.
2. Add a few (or click **Seed**). Use **+30m / +1h** to age them — watch them go
   AMBER → RED → CRITICAL and the alert banner appear.
3. The watchdog runs on its own; **Start** / **Mark done** on each note.

## Tables (auto-created)
`demo_doctors`, `demo_mds`, `live_notes`, `live_events`, `live_state`.
The 500-row `providers` / `mds` tables (from `schema_load.sql`) are only needed
for the analytics deliverables, not for this live demo.

## Batch vs single + MDS status
- **Sending: Single / Batch.** In the form, choose Batch and enter how many notes
  the doctor is sending; a batch routes each note by pure Match Score 1 (no spreading).
  Batch-sender doctors default to Batch automatically. Single = one note.
- **MDS status.** Each MDS card shows a status pill — Idle / Available / Busy /
  At capacity / Firefighting (with red-waiting count) — next to which notes are
  assigned to it.
- **MDS done.** Each note has **Start** (in progress) and **Mark done** (the MDS
  confirms completion → the note leaves the queue and frees a slot).
