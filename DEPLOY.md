# Deploying Commure AI Scribe (live public URL)

The whole system now runs as **one service**: the Flask backend serves the API at
`/api`, the React app at `/`, and the dashboard at `/dashboard`. So you deploy a
single web service + a MySQL database, and everyone visits one URL.

Nothing to configure in the frontends — they call the API on the same origin
automatically (localhost only when you run Vite in dev on port 5173).

Pick the path that fits:

---

## Option A — Instant public link (ngrok) · ~3 minutes

Best for a live demo / a link to hand in while your laptop is on. No accounts to
wire up, no cloud.

1. Build the frontend once so the backend can serve it:
   ```bash
   cd Commure/matcher && npm install && npm run build
   ```
2. Start the backend (it now serves the app + dashboard too):
   ```bash
   cd Commure && python3 live_queue_server.py     # http://localhost:5002
   ```
3. In a second terminal, expose it:
   ```bash
   brew install ngrok        # once
   ngrok http 5002
   ```
   ngrok prints a public URL like `https://xxxx.ngrok-free.app`.
   - App:       `https://xxxx.ngrok-free.app/`
   - Dashboard: `https://xxxx.ngrok-free.app/dashboard`

The link is live as long as your laptop + ngrok are running.

---

## Option B — Permanent 24/7 URL (Railway) · recommended

Railway hosts the app **and** a MySQL database in one project and gives you a
public domain. Uses the included `Dockerfile` (nothing else to set up).

1. Put the `Commure` folder in a GitHub repo (new repo → push).
2. Go to **railway.app** → **New Project** → **Deploy from GitHub repo** → pick it.
   Railway sees the `Dockerfile` and builds it.
3. In the same project: **New → Database → Add MySQL**. Railway provisions it.
4. Open your **app service → Variables** and add these five (using Railway's
   reference syntax so they point at the MySQL service):
   ```
   DB_HOST = ${{MySQL.MYSQLHOST}}
   DB_PORT = ${{MySQL.MYSQLPORT}}
   DB_USER = ${{MySQL.MYSQLUSER}}
   DB_PASS = ${{MySQL.MYSQLPASSWORD}}
   DB_NAME = ${{MySQL.MYSQLDATABASE}}
   ```
   (The app also auto-maps `MYSQLHOST/...` if you prefer to expose those instead.)
5. **App service → Settings → Networking → Generate Domain.** That URL is your
   live site. `/` is the app, `/dashboard` is the dashboard.

The app seeds its own tables on first boot (6 doctors, 5 MDS) — no SQL to run.

> Render works too, but Render has no managed MySQL — you'd point the same five
> `DB_*` vars at an external MySQL (e.g. a Railway MySQL, or Aiven's free tier).

---

## Option C — One-command full stack (Docker Compose) · local or a VM

Runs MySQL + the app together. Great for a clean local run, or on any cloud VM.

```bash
cd Commure
docker compose up --build
```
Then open **http://localhost:8080** (app) and **http://localhost:8080/dashboard**.

To put this on the internet: rent a small VM (DigitalOcean/EC2/etc.), install
Docker, copy the folder up, run the same command, open port 8080, and point a
domain at the VM's IP.

---

## Reset the database (clean slate before deploying)

Local:
```bash
mysql -u commure -pcommure commure -e "DROP TABLE IF EXISTS live_notes, live_events, live_state, demo_doctors, demo_mds, quality_issues;"
```
Docker Compose:
```bash
docker compose down -v      # -v wipes the MySQL volume
docker compose up --build
```
Either way the backend recreates and re-seeds everything on next start.

---

## Notes
- Production server is **gunicorn** (in the Dockerfile / Procfile), single worker
  so there's one watchdog thread and a consistent in-memory cache; MySQL is the
  source of truth so a restart restores every queue.
- The platform's `PORT` env var is honoured automatically.
- Managed MySQL sometimes needs SSL; Railway's internal networking does not.
