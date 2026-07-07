import { useState, useEffect, useCallback, useRef } from "react";

// Backend: live_queue_server.py (browser -> API -> MySQL). Port 5002.
// In Vite dev (port 5173) talk to the local backend; when served by the deployed
// backend, use same-origin so it works on any public URL with no config.
const API_BASE = (typeof location !== "undefined" && location.port === "5173") ? "http://localhost:5002" : "";

const LEVEL = {
  GREEN:    { fg: "#166534", bg: "#dcfce7", dot: "#22c55e", label: "Green" },
  AMBER:    { fg: "#92400e", bg: "#fef3c7", dot: "#f59e0b", label: "Amber" },
  RED:      { fg: "#991b1b", bg: "#fee2e2", dot: "#ef4444", label: "Red" },
  CRITICAL: { fg: "#7f1d1d", bg: "#fecaca", dot: "#b91c1c", label: "Critical" },
};

const fmtLeft = (m) => {
  if (m == null) return "—";
  const neg = m < 0, a = Math.abs(m);
  const h = Math.floor(a / 60), mm = Math.floor(a % 60), s = Math.floor((a * 60) % 60);
  if (h > 0) return `${neg ? "-" : ""}${h}h ${mm}m`;
  return `${neg ? "-" : ""}${mm}m ${s}s`;
};
const fmtTime = (e) => new Date(e * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
const fmtFull = (e) => new Date(e * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
const levelOf = (m) => (m <= 60 ? "CRITICAL" : m <= 120 ? "RED" : m <= 240 ? "AMBER" : "GREEN");

function Btn({ children, onClick, disabled, variant = "primary", small }) {
  const s = {
    primary: { bg: "#2563eb", fg: "#fff", bd: "#2563eb" },
    secondary: { bg: "#fff", fg: "#334155", bd: "#cbd5e1" },
    warning: { bg: "#fff7ed", fg: "#c2410c", bd: "#fdba74" },
    success: { bg: "#16a34a", fg: "#fff", bd: "#16a34a" },
  }[variant];
  return (
    <button onClick={onClick} disabled={disabled}
      style={{ background: s.bg, color: s.fg, border: `1px solid ${s.bd}`, borderRadius: 7,
        padding: small ? "4px 10px" : "8px 14px", fontSize: small ? 12 : 13, fontWeight: 600,
        cursor: disabled ? "not-allowed" : "pointer", opacity: disabled ? 0.5 : 1, whiteSpace: "nowrap" }}>
      {children}
    </button>
  );
}
function Pill({ level }) {
  const c = LEVEL[level] || LEVEL.GREEN;
  return (
    <span style={{ display: "inline-flex", alignItems: "center", gap: 5, background: c.bg, color: c.fg,
      borderRadius: 999, padding: "2px 9px", fontSize: 11, fontWeight: 700, textTransform: "uppercase", letterSpacing: 0.4 }}>
      <span style={{ width: 7, height: 7, borderRadius: 999, background: c.dot }} />{c.label}
    </span>
  );
}

export default function LiveQueue() {
  const [meta, setMeta] = useState(null);
  const [form, setForm] = useState({ doctor_id: "", specialty: "", ehr_system: "", sla_tier: 12, note_text: "", mode: "single", batch_count: 3 });
  const [data, setData] = useState(null);
  const [clockOffset, setClockOffset] = useState(0);
  const [error, setError] = useState("");
  const [toast, setToast] = useState("");
  const [showCompleted, setShowCompleted] = useState(false);
  const [, setTick] = useState(0);                 // 1s heartbeat -> live countdown
  const toastTimer = useRef(null);
  const seenAlerts = useRef(new Set());
  // add-provider + quality-issue panels
  const [addOpen, setAddOpen] = useState(false);
  const [addForm, setAddForm] = useState({ name: "", specialty: "Cardiology", ehr_system: "Epic", sla_tier: 12, avg_notes_per_day: 12, batch_sending: false, timezone: "EST" });
  const [qOpen, setQOpen] = useState(false);
  const [qForm, setQForm] = useState({ doctor_id: "", mds_id: "", note_id: "", issue_text: "" });
  const [issues, setIssues] = useState([]);
  const [mdsOpen, setMdsOpen] = useState(false);
  const [mdsForm, setMdsForm] = useState({ mds_name: "", primary_specialty: "", secondary_specialty: "", primary_ehr: "Epic", secondary_ehr: "", capacity_notes_per_day: 30, universal_pool: false });

  const flash = (m) => { setToast(m); clearTimeout(toastTimer.current); toastTimer.current = setTimeout(() => setToast(""), 2600); };
  const jsonBody = (o) => ({ method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(o) });

  const call = useCallback(async (path, opts) => {
    try {
      const res = await fetch(`${API_BASE}${path}`, opts);
      if (!res.ok) { const b = await res.json().catch(() => ({})); throw new Error(b.error || `API ${res.status}`); }
      setError(""); return res.json();
    } catch (e) {
      setError(`Can't reach the backend at ${API_BASE}. Is live_queue_server.py running? (${e.message})`);
      throw e;
    }
  }, []);

  const applyData = useCallback((q) => {
    if (!q) return;
    setData(q);
    if (typeof q.clock_offset === "number") setClockOffset(q.clock_offset);
  }, []);
  const refresh = useCallback(async () => { const q = await call("/api/queues").catch(() => null); applyData(q); }, [call, applyData]);

  // boot
  useEffect(() => {
    call("/api/meta").then((m) => {
      setMeta(m);
      if (m.doctors?.length) {
        const d = m.doctors[0];
        setForm((f) => ({ ...f, doctor_id: d.doctor_id, specialty: d.specialty, ehr_system: d.ehr_system, sla_tier: d.sla_tier }));
      }
      if (typeof m.clock_offset === "number") setClockOffset(m.clock_offset);
    }).catch(() => {});
    refresh();
  }, [call, refresh]);

  // poll queues every 3s (catches the always-on background watchdog)
  useEffect(() => { const iv = setInterval(refresh, 3000); return () => clearInterval(iv); }, [refresh]);
  // 1s heartbeat so countdowns tick smoothly between polls
  useEffect(() => { const iv = setInterval(() => setTick((t) => t + 1), 1000); return () => clearInterval(iv); }, []);

  // Safety net: once meta is loaded, guarantee the form is populated from the
  // first doctor (covers any case where the initial load didn't set defaults).
  useEffect(() => {
    if (meta?.doctors?.length && !form.doctor_id) {
      const d = meta.doctors[0];
      setForm((f) => ({ ...f, doctor_id: d.doctor_id, specialty: d.specialty, ehr_system: d.ehr_system, sla_tier: d.sla_tier, mode: d.batch_sending ? "batch" : "single" }));
    }
  }, [meta]);  // eslint-disable-line

  const effNow = Date.now() / 1000 + clockOffset;
  const timing = (note) => { const ml = (note.sla_deadline - effNow) / 60; return { ml, level: levelOf(ml) }; };

  // gather alerts (RED/CRITICAL) + toast on new ones
  const alerts = [];
  if (data) {
    for (const Q of data.queues) for (const n of Q.notes) {
      const { ml, level } = timing(n);
      if (level === "RED" || level === "CRITICAL") alerts.push({ ...n, ml, level, mds: Q.mds_id, mds_name: Q.mds_name });
    }
  }
  useEffect(() => {
    for (const a of alerts) {
      const key = `${a.id}:${a.level}`;
      if (!seenAlerts.current.has(key)) {
        seenAlerts.current.add(key);
        if (data) flash(`⚠ ${a.id} (${a.doctor_name || "note"}) is ${a.level} on ${a.mds_name} — ${fmtLeft(a.ml)} left`);
      }
    }
  });  // eslint-disable-line

  const selectDoctor = (id) => {
    const d = meta?.doctors.find((x) => x.doctor_id === id);
    setForm((f) => ({ ...f, doctor_id: id, ...(d ? { specialty: d.specialty, ehr_system: d.ehr_system, sla_tier: d.sla_tier, mode: d.batch_sending ? "batch" : "single" } : {}) }));
  };
  const submitNote = async () => {
    if (!form.specialty || !form.ehr_system) return;
    const batch = form.mode === "batch";
    const count = batch ? Math.max(2, Math.min(Number(form.batch_count) || 2, 50)) : 1;
    const payload = { doctor_id: form.doctor_id, specialty: form.specialty, ehr_system: form.ehr_system,
      sla_tier: Number(form.sla_tier), note_text: form.note_text, batch_count: count };
    const r = await call("/api/notes", jsonBody(payload)).catch(() => null);
    if (r) {
      applyData(r.queues);
      if (r.notes) flash(`Batch of ${r.batch} routed across ${r.spread} MDS`);
      else { const dest = r.note.assigned_mds === "UNIVERSAL_POOL" ? "the Universal Pool" : r.note.assigned_mds;
        flash(`${r.note.id} routed to ${dest} — score ${r.note.score ?? "—"}`); }
      setForm((f) => ({ ...f, note_text: "" }));
    }
  };
  const act = async (path) => { const r = await call(path, { method: "POST" }).catch(() => null); if (r) applyData(r.queues || r); };
  const advance = async (m) => { const r = await call("/api/clock/advance", jsonBody({ minutes: m })).catch(() => null); if (r) applyData(r.queues); };
  const tick = async () => { const r = await call("/api/watchdog/tick", { method: "POST" }).catch(() => null); if (r) { applyData(r.queues); flash("Watchdog cycle run"); } };

  const loadIssues = useCallback(async () => {
    const r = await call("/api/quality-issues").catch(() => null);
    if (r) setIssues(r.issues || []);
  }, [call]);
  const addDoctor = async () => {
    if (!addForm.name.trim()) { flash("Enter a provider name"); return; }
    const r = await call("/api/doctors", jsonBody({ ...addForm, sla_tier: Number(addForm.sla_tier), avg_notes_per_day: Number(addForm.avg_notes_per_day) })).catch(() => null);
    if (r) {
      setMeta((m) => ({ ...m, doctors: r.doctors, specialties: r.specialties, ehr_systems: r.ehr_systems }));
      selectDoctor(r.doctor.doctor_id);           // auto-select the new provider
      flash(`Added ${r.doctor.name} (${r.doctor.doctor_id})`);
      setAddForm((f) => ({ ...f, name: "" })); setAddOpen(false);
    }
  };
  const raiseIssue = async () => {
    if (!qForm.mds_id) { flash("Pick the MDS the issue is about"); return; }
    if (!qForm.issue_text.trim()) { flash("Describe the issue"); return; }
    const raiser = qForm.doctor_id || form.doctor_id;
    const r = await call("/api/quality-issues", jsonBody({ ...qForm, doctor_id: raiser })).catch(() => null);
    if (r) { flash("Quality issue raised"); setQForm((f) => ({ ...f, note_id: "", issue_text: "" })); loadIssues(); }
  };
  const addMds = async () => {
    if (!mdsForm.mds_name.trim()) { flash("Enter an MDS name"); return; }
    if (!mdsForm.primary_specialty.trim()) { flash("Enter a primary specialty"); return; }
    const r = await call("/api/mds", jsonBody({ ...mdsForm, capacity_notes_per_day: Number(mdsForm.capacity_notes_per_day) })).catch(() => null);
    if (r) {
      setMeta((m) => ({ ...m, mds: r.mds, specialties: r.specialties, ehr_systems: r.ehr_systems }));
      flash(`Added ${mdsForm.mds_name} (${r.created})`);
      setMdsForm((f) => ({ ...f, mds_name: "", primary_specialty: "", secondary_specialty: "", secondary_ehr: "" }));
      setMdsOpen(false);
    }
  };

  // default the quality-issue selectors + load existing issues once meta is ready
  useEffect(() => {
    if (meta?.doctors?.length) {
      setQForm((q) => ({ ...q, doctor_id: q.doctor_id || meta.doctors[0].doctor_id, mds_id: q.mds_id || (meta.mds?.[0]?.mds_id || "") }));
      loadIssues();
    }
  }, [meta, loadIssues]);

  const card = { background: "#fff", borderRadius: 10, border: "1px solid #e2e8f0", padding: 18, marginBottom: 16 };
  const label = { fontSize: 10, fontWeight: 700, color: "#64748b", textTransform: "uppercase", letterSpacing: 0.6, marginBottom: 4, display: "block" };
  const input = { width: "100%", padding: "8px 10px", borderRadius: 7, border: "1px solid #cbd5e1", fontSize: 13, boxSizing: "border-box", background: "#fff", color: "#1e293b", colorScheme: "light" };
  const counts = data?.counts || { GREEN: 0, AMBER: 0, RED: 0, CRITICAL: 0 };
  const selectedDoc = meta?.doctors.find((d) => d.doctor_id === form.doctor_id);
  const wd = data?.watchdog_interval || meta?.watchdog_interval || 15;

  return (
    <div style={{ fontFamily: "'Inter',system-ui,sans-serif", maxWidth: 1180, margin: "0 auto", padding: "24px 16px", color: "#1e293b", colorScheme: "light" }}>
      {toast && <div style={{ position: "fixed", top: 16, left: "50%", transform: "translateX(-50%)", zIndex: 999,
        background: "#0f172a", color: "#fff", padding: "10px 22px", borderRadius: 8, fontSize: 13, fontWeight: 600, boxShadow: "0 4px 20px rgba(0,0,0,.25)" }}>{toast}</div>}

      <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", marginBottom: 16, flexWrap: "wrap", gap: 10 }}>
        <div>
          <div style={{ fontSize: 11, fontWeight: 600, color: "#2563eb", textTransform: "uppercase", letterSpacing: 1.5 }}>Commure AI Scribe</div>
          <h1 style={{ fontSize: 20, fontWeight: 800, margin: 0, color: "#0f172a" }}>Live Queue &amp; Watchdog</h1>
          <div style={{ fontSize: 12, color: "#64748b", marginTop: 3 }}>
            Clock: <b>{fmtFull(effNow)}</b>{clockOffset ? <span style={{ color: "#c2410c" }}> (+{Math.round(clockOffset / 60)}m jump)</span> : null}
            {meta && <> · {meta.doctors?.length} doctors · {meta.roster_size} MDS in backend</>}
          </div>
          <div style={{ fontSize: 11, marginTop: 4, display: "inline-flex", alignItems: "center", gap: 6, color: "#16a34a", fontWeight: 700 }}>
            <span style={{ width: 8, height: 8, borderRadius: 999, background: "#16a34a", boxShadow: "0 0 0 3px #dcfce7" }} />
            Watchdog running automatically (every {wd}s)
          </div>
        </div>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
          <span style={{ fontSize: 10, color: "#94a3b8", fontWeight: 700, alignSelf: "center" }}>JUMP CLOCK</span>
          <Btn variant="secondary" small onClick={() => advance(5)}>+5m</Btn>
          <Btn variant="secondary" small onClick={() => advance(30)}>+30m</Btn>
          <Btn variant="secondary" small onClick={() => advance(60)}>+1h</Btn>
          <Btn onClick={tick}>Run watchdog now</Btn>
          <Btn variant="secondary" onClick={() => act("/api/seed")}>Seed</Btn>
          <Btn variant="warning" onClick={() => act("/api/reset")}>Reset</Btn>
        </div>
      </div>

      {error && <div style={{ ...card, background: "#fef2f2", border: "1px solid #fca5a5", color: "#991b1b", fontSize: 13 }}>{error}</div>}

      {/* Notification banner for RED/CRITICAL */}
      {alerts.length > 0 && (
        <div style={{ ...card, background: "#fef2f2", border: "1px solid #fca5a5", marginBottom: 16 }}>
          <div style={{ fontWeight: 800, color: "#991b1b", fontSize: 14, marginBottom: 8 }}>
            ⚠ {alerts.length} note{alerts.length > 1 ? "s" : ""} need attention — MDS notified
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
            {alerts.sort((a, b) => a.ml - b.ml).map((a) => (
              <span key={a.id} style={{ fontSize: 12, background: LEVEL[a.level].bg, color: LEVEL[a.level].fg, borderRadius: 7, padding: "4px 10px", fontWeight: 600 }}>
                {a.id} · {a.doctor_name} → {a.mds_name} · {a.level} · {fmtLeft(a.ml)} left
              </span>
            ))}
          </div>
        </div>
      )}

      <div style={{ display: "grid", gridTemplateColumns: "330px 1fr", gap: 16, alignItems: "start" }}>
        {/* Left — intake */}
        <div>
          <div style={card}>
            <div style={{ fontSize: 14, fontWeight: 700, marginBottom: 2 }}>Submit a note</div>
            <div style={{ fontSize: 11, color: "#94a3b8", marginBottom: 14 }}>Pick a doctor — specialty, EHR &amp; SLA auto-fill (editable). Timestamp is automatic.</div>

            <div style={{ marginBottom: 12 }}>
              <label style={label}>Doctor</label>
              <select style={input} value={form.doctor_id} onChange={(e) => selectDoctor(e.target.value)}>
                <option value="" disabled>Choose a doctor…</option>
                {meta?.doctors?.map((d) => <option key={d.doctor_id} value={d.doctor_id}>{d.name} — {d.specialty} / {d.ehr_system} / {d.sla_tier}h</option>)}
              </select>
            </div>
            <div style={{ marginBottom: 12 }}>
              <label style={label}>Specialty</label>
              <select style={input} value={form.specialty} onChange={(e) => setForm({ ...form, specialty: e.target.value })}>
                {meta?.specialties?.map((s) => <option key={s}>{s}</option>)}
              </select>
            </div>
            <div style={{ marginBottom: 12 }}>
              <label style={label}>EHR system</label>
              <select style={input} value={form.ehr_system} onChange={(e) => setForm({ ...form, ehr_system: e.target.value })}>
                {meta?.ehr_systems?.map((s) => <option key={s}>{s}</option>)}
              </select>
            </div>
            <div style={{ marginBottom: 12 }}>
              <label style={label}>SLA turnaround</label>
              <select style={input} value={form.sla_tier} onChange={(e) => setForm({ ...form, sla_tier: e.target.value })}>
                {(meta?.sla_tiers || [12, 24, 48]).map((t) => <option key={t} value={t}>{t} hours</option>)}
              </select>
            </div>
            <div style={{ marginBottom: 12 }}>
              <label style={label}>Sending</label>
              <div style={{ display: "flex", border: "1px solid #cbd5e1", borderRadius: 7, overflow: "hidden" }}>
                {["single", "batch"].map((mode) => (
                  <button key={mode} onClick={() => setForm({ ...form, mode })}
                    style={{ flex: 1, padding: "8px 0", fontSize: 13, fontWeight: 700, cursor: "pointer", border: "none",
                      background: form.mode === mode ? "#2563eb" : "#fff", color: form.mode === mode ? "#fff" : "#475569", textTransform: "capitalize" }}>
                    {mode}
                  </button>
                ))}
              </div>
              {form.mode === "batch" && (
                <>
                  <div style={{ marginTop: 8, display: "flex", alignItems: "center", gap: 8 }}>
                    <span style={{ fontSize: 12, color: "#475569" }}>Notes in batch:</span>
                    <input type="number" min={2} max={50} value={form.batch_count}
                      onChange={(e) => setForm({ ...form, batch_count: e.target.value })}
                      style={{ ...input, width: 72, padding: "6px 8px" }} />
                  </div>
                  <div style={{ fontSize: 10.5, color: "#94a3b8", marginTop: 4 }}>The burst is split across several MDS (batch smoothing).</div>
                </>
              )}
            </div>
            <div style={{ marginBottom: 14 }}>
              <label style={label}>Note</label>
              <textarea style={{ ...input, minHeight: 56, resize: "vertical" }} value={form.note_text}
                placeholder="Ambient-AI note content…" onChange={(e) => setForm({ ...form, note_text: e.target.value })} />
            </div>
            <Btn onClick={submitNote} disabled={!meta}>{form.mode === "batch" ? `Route batch (${form.batch_count})` : "Route note"}</Btn>
          </div>

          {selectedDoc && (
            <div style={{ ...card, background: "#f8fafc" }}>
              <div style={{ fontSize: 11, fontWeight: 700, color: "#475569", textTransform: "uppercase", letterSpacing: 0.5, marginBottom: 8 }}>Resolved in the backend</div>
              <div style={{ fontSize: 12, color: "#475569", lineHeight: 1.8 }}>
                Doctor: <b>{selectedDoc.name}</b><br />
                Capacity: <b>{selectedDoc.avg_notes_per_day} notes/day</b><br />
                Timezone: <b>{selectedDoc.timezone}</b> · Batch: <b>{selectedDoc.batch_sending ? "Yes" : "No"}</b><br />
                MDS roster + matching: <b>backend</b>
              </div>
            </div>
          )}

          {/* Add a provider manually (matches demo_doctors) */}
          <div style={card}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", cursor: "pointer" }} onClick={() => setAddOpen((s) => !s)}>
              <div style={{ fontSize: 14, fontWeight: 700 }}>Add a provider</div>
              <span style={{ fontSize: 12, color: "#2563eb" }}>{addOpen ? "Close" : "+ New"}</span>
            </div>
            {addOpen && (
              <div style={{ marginTop: 12 }}>
                <div style={{ marginBottom: 10 }}><label style={label}>Name</label>
                  <input style={input} value={addForm.name} placeholder="Dr. Gupta" onChange={(e) => setAddForm({ ...addForm, name: e.target.value })} /></div>
                <div style={{ marginBottom: 10 }}><label style={label}>Specialty</label>
                  <select style={input} value={addForm.specialty} onChange={(e) => setAddForm({ ...addForm, specialty: e.target.value })}>
                    {meta?.specialties?.map((s) => <option key={s}>{s}</option>)}</select></div>
                <div style={{ marginBottom: 10 }}><label style={label}>EHR system</label>
                  <select style={input} value={addForm.ehr_system} onChange={(e) => setAddForm({ ...addForm, ehr_system: e.target.value })}>
                    {meta?.ehr_systems?.map((s) => <option key={s}>{s}</option>)}</select></div>
                <div style={{ display: "flex", gap: 8, marginBottom: 10 }}>
                  <div style={{ flex: 1 }}><label style={label}>SLA (h)</label>
                    <select style={input} value={addForm.sla_tier} onChange={(e) => setAddForm({ ...addForm, sla_tier: e.target.value })}>
                      {(meta?.sla_tiers || [12, 24, 48]).map((t) => <option key={t} value={t}>{t}</option>)}</select></div>
                  <div style={{ flex: 1 }}><label style={label}>Capacity/day</label>
                    <input type="number" min={1} style={input} value={addForm.avg_notes_per_day} onChange={(e) => setAddForm({ ...addForm, avg_notes_per_day: e.target.value })} /></div>
                </div>
                <div style={{ display: "flex", gap: 8, marginBottom: 12, alignItems: "flex-end" }}>
                  <div style={{ flex: 1 }}><label style={label}>Timezone</label>
                    <select style={input} value={addForm.timezone} onChange={(e) => setAddForm({ ...addForm, timezone: e.target.value })}>
                      {["EST", "CST", "MST", "PST"].map((t) => <option key={t}>{t}</option>)}</select></div>
                  <label style={{ flex: 1, fontSize: 12, color: "#475569", display: "flex", alignItems: "center", gap: 6, paddingBottom: 8 }}>
                    <input type="checkbox" checked={addForm.batch_sending} onChange={(e) => setAddForm({ ...addForm, batch_sending: e.target.checked })} /> Batch sender</label>
                </div>
                <Btn onClick={addDoctor}>Add provider</Btn>
              </div>
            )}
          </div>

          {/* Add an MDS manually (matches demo_mds) — seed still loads on boot */}
          <div style={card}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", cursor: "pointer" }} onClick={() => setMdsOpen((s) => !s)}>
              <div style={{ fontSize: 14, fontWeight: 700 }}>Add an MDS</div>
              <span style={{ fontSize: 12, color: "#2563eb" }}>{mdsOpen ? "Close" : "+ New"}</span>
            </div>
            {mdsOpen && (
              <div style={{ marginTop: 12 }}>
                <div style={{ marginBottom: 10 }}><label style={label}>Name</label>
                  <input style={input} value={mdsForm.mds_name} placeholder="Morgan" onChange={(e) => setMdsForm({ ...mdsForm, mds_name: e.target.value })} /></div>
                <div style={{ display: "flex", gap: 8, marginBottom: 10 }}>
                  <div style={{ flex: 1 }}><label style={label}>Primary specialty</label>
                    <input style={input} list="specs" value={mdsForm.primary_specialty} placeholder="Neurology" onChange={(e) => setMdsForm({ ...mdsForm, primary_specialty: e.target.value })} /></div>
                  <div style={{ flex: 1 }}><label style={label}>2° specialty</label>
                    <input style={input} list="specs" value={mdsForm.secondary_specialty} placeholder="optional" onChange={(e) => setMdsForm({ ...mdsForm, secondary_specialty: e.target.value })} /></div>
                </div>
                <div style={{ display: "flex", gap: 8, marginBottom: 10 }}>
                  <div style={{ flex: 1 }}><label style={label}>Primary EHR</label>
                    <input style={input} list="ehrs" value={mdsForm.primary_ehr} placeholder="Cerner" onChange={(e) => setMdsForm({ ...mdsForm, primary_ehr: e.target.value })} /></div>
                  <div style={{ flex: 1 }}><label style={label}>2° EHR</label>
                    <input style={input} list="ehrs" value={mdsForm.secondary_ehr} placeholder="optional" onChange={(e) => setMdsForm({ ...mdsForm, secondary_ehr: e.target.value })} /></div>
                </div>
                <datalist id="specs">{meta?.specialties?.map((s) => <option key={s} value={s} />)}</datalist>
                <datalist id="ehrs">{meta?.ehr_systems?.map((s) => <option key={s} value={s} />)}</datalist>
                <div style={{ display: "flex", gap: 8, marginBottom: 12, alignItems: "flex-end" }}>
                  <div style={{ flex: 1 }}><label style={label}>Capacity/day</label>
                    <input type="number" min={1} style={input} value={mdsForm.capacity_notes_per_day} onChange={(e) => setMdsForm({ ...mdsForm, capacity_notes_per_day: e.target.value })} /></div>
                  <label style={{ flex: 1, fontSize: 12, color: "#475569", display: "flex", alignItems: "center", gap: 6, paddingBottom: 8 }}>
                    <input type="checkbox" checked={mdsForm.universal_pool} onChange={(e) => setMdsForm({ ...mdsForm, universal_pool: e.target.checked })} /> Universal pool</label>
                </div>
                <Btn onClick={addMds}>Add MDS</Btn>
              </div>
            )}
          </div>

          {/* Raise a quality issue (provider -> MDS + note) */}
          <div style={card}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", cursor: "pointer" }} onClick={() => setQOpen((s) => !s)}>
              <div style={{ fontSize: 14, fontWeight: 700 }}>Raise a quality issue</div>
              <span style={{ fontSize: 12, color: "#2563eb" }}>{qOpen ? "Close" : "+ Flag"}</span>
            </div>
            {qOpen && (
              <div style={{ marginTop: 12 }}>
                <div style={{ marginBottom: 10 }}><label style={label}>Raised by (provider)</label>
                  <select style={input} value={qForm.doctor_id} onChange={(e) => setQForm({ ...qForm, doctor_id: e.target.value })}>
                    {meta?.doctors?.map((d) => <option key={d.doctor_id} value={d.doctor_id}>{d.name}</option>)}</select></div>
                <div style={{ marginBottom: 10 }}><label style={label}>MDS with the issue</label>
                  <select style={input} value={qForm.mds_id} onChange={(e) => setQForm({ ...qForm, mds_id: e.target.value })}>
                    <option value="" disabled>Choose an MDS…</option>
                    {meta?.mds?.map((m) => <option key={m.mds_id} value={m.mds_id}>{m.mds_name} ({m.mds_id}) — {m.specialty}</option>)}</select></div>
                <div style={{ marginBottom: 10 }}><label style={label}>Note ID (optional)</label>
                  <input style={input} value={qForm.note_id} placeholder="e.g. N0026" onChange={(e) => setQForm({ ...qForm, note_id: e.target.value })} /></div>
                <div style={{ marginBottom: 12 }}><label style={label}>Issue</label>
                  <textarea style={{ ...input, minHeight: 60, resize: "vertical" }} value={qForm.issue_text} placeholder="What was wrong with the work?" onChange={(e) => setQForm({ ...qForm, issue_text: e.target.value })} /></div>
                <Btn variant="warning" onClick={raiseIssue}>Submit issue</Btn>
              </div>
            )}
            {issues.length > 0 && (
              <div style={{ marginTop: 14, borderTop: "1px solid #f1f5f9", paddingTop: 10 }}>
                <div style={{ fontSize: 10, fontWeight: 700, color: "#64748b", textTransform: "uppercase", letterSpacing: 0.5, marginBottom: 6 }}>Recent issues ({issues.length})</div>
                <div style={{ maxHeight: 180, overflowY: "auto", display: "flex", flexDirection: "column", gap: 7 }}>
                  {issues.map((it) => (
                    <div key={it.id} style={{ fontSize: 11.5, background: "#fff7ed", border: "1px solid #fed7aa", borderRadius: 7, padding: "7px 9px" }}>
                      <div style={{ fontWeight: 700, color: "#9a3412" }}>{it.raised_by_name} → {it.mds_name}{it.note_id ? ` · ${it.note_id}` : ""}</div>
                      <div style={{ color: "#7c2d12", marginTop: 2 }}>{it.issue_text}</div>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        </div>

        {/* Right — board */}
        <div>
          <div style={{ display: "flex", gap: 10, marginBottom: 16, flexWrap: "wrap" }}>
            {["GREEN", "AMBER", "RED", "CRITICAL"].map((lv) => (
              <div key={lv} style={{ flex: "1 1 120px", background: LEVEL[lv].bg, borderRadius: 10, padding: "12px 14px" }}>
                <div style={{ fontSize: 22, fontWeight: 800, color: LEVEL[lv].fg }}>{counts[lv]}</div>
                <div style={{ fontSize: 11, fontWeight: 700, color: LEVEL[lv].fg, textTransform: "uppercase", letterSpacing: 0.5 }}>{LEVEL[lv].label}</div>
              </div>
            ))}
          </div>

          {(!data || (data.queues.length === 0 && data.pool.notes.length === 0)) ? (
            <div style={{ ...card, textAlign: "center", color: "#94a3b8", fontSize: 13, padding: 40 }}>No notes in any queue yet. Submit a note, or use Seed to load a few.</div>
          ) : (
            <>
              {data.queues.map((q) => <MdsQueue key={q.mds_id} q={q} timing={timing} onOpen={(id) => act(`/api/notes/${id}/open`)} onComplete={(id) => act(`/api/notes/${id}/complete`)} />)}
              {data.pool.notes.length > 0 && <PoolQueue notes={data.pool.notes} timing={timing} onComplete={(id) => act(`/api/notes/${id}/complete`)} />}
            </>
          )}

          {data && data.completed.length > 0 && (
            <div style={card}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", cursor: "pointer" }} onClick={() => setShowCompleted((s) => !s)}>
                <div style={{ fontSize: 13, fontWeight: 700, color: "#334155" }}>Finished ({data.completed.length})</div>
                <span style={{ fontSize: 12, color: "#2563eb" }}>{showCompleted ? "Hide" : "Show"}</span>
              </div>
              {showCompleted && <div style={{ marginTop: 10, fontSize: 12, color: "#64748b" }}>
                {data.completed.map((n) => <div key={n.id} style={{ padding: "5px 0", borderBottom: "1px solid #f1f5f9" }}><b>{n.id}</b> · {n.doctor_name} · {n.specialty}/{n.ehr_system} · finished on {n.assigned_mds}</div>)}
              </div>}
            </div>
          )}

          {data && data.events.length > 0 && (
            <div style={{ ...card, background: "#0f172a", color: "#e2e8f0" }}>
              <div style={{ fontSize: 11, fontWeight: 700, textTransform: "uppercase", letterSpacing: 0.6, color: "#94a3b8", marginBottom: 8 }}>Watchdog &amp; routing log</div>
              <div style={{ fontFamily: "ui-monospace,Menlo,monospace", fontSize: 11.5, lineHeight: 1.9, maxHeight: 220, overflowY: "auto" }}>
                {data.events.slice().reverse().map((e, i) => (
                  <div key={i}><span style={{ color: e.level === 3 ? "#f87171" : e.level === 2 ? "#fbbf24" : "#64748b", fontWeight: 700 }}>L{e.level}</span>{"  "}<span style={{ color: "#64748b" }}>{fmtTime(e.t)}</span>{"  "}{e.msg}</div>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

function MdsQueue({ q, timing, onOpen, onComplete }) {
  const utilPct = Math.round(q.utilization * 100);
  const utilColor = utilPct >= 85 ? "#dc2626" : utilPct >= 60 ? "#d97706" : "#16a34a";
  const statusColor = {
    "Idle": { fg: "#475569", bg: "#f1f5f9" }, "Available": { fg: "#166534", bg: "#dcfce7" },
    "Busy": { fg: "#92400e", bg: "#fef3c7" }, "At capacity": { fg: "#991b1b", bg: "#fee2e2" },
    "Firefighting": { fg: "#7f1d1d", bg: "#fecaca" },
  }[q.status] || { fg: "#475569", bg: "#f1f5f9" };
  return (
    <div style={{ background: "#fff", borderRadius: 10, border: "1px solid #e2e8f0", padding: 16, marginBottom: 14 }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12, flexWrap: "wrap", gap: 6 }}>
        <div>
          <span style={{ fontSize: 14, fontWeight: 800, color: "#0f172a" }}>{q.mds_name}</span>
          <span style={{ fontSize: 12, color: "#94a3b8", marginLeft: 8 }}>{q.mds_id}</span>
          <span style={{ marginLeft: 8, fontSize: 10, fontWeight: 700, color: statusColor.fg, background: statusColor.bg, padding: "2px 8px", borderRadius: 999, textTransform: "uppercase", letterSpacing: 0.4 }}>
            {q.status}{q.red_count > 0 ? ` · ${q.red_count} red` : ""}
          </span>
          <div style={{ fontSize: 12, color: "#64748b", marginTop: 2 }}>{q.specialty} · {q.ehr_system}{q.secondary_specialty && q.secondary_specialty !== "All" && <> · 2°&nbsp;{q.secondary_specialty}</>}</div>
        </div>
        <div style={{ textAlign: "right" }}>
          <div style={{ fontSize: 13, fontWeight: 700, color: utilColor }}>{utilPct}% booked</div>
          <div style={{ fontSize: 11, color: "#94a3b8" }}>{q.load}/{q.capacity} notes/day</div>
        </div>
      </div>
      {q.notes.map((n) => <NoteRow key={n.id} n={n} timing={timing} onOpen={onOpen} onComplete={onComplete} />)}
    </div>
  );
}
function PoolQueue({ notes, timing, onComplete }) {
  return (
    <div style={{ background: "#f0fdf4", borderRadius: 10, border: "1px solid #bbf7d0", padding: 16, marginBottom: 14 }}>
      <div style={{ fontSize: 14, fontWeight: 800, color: "#166534", marginBottom: 4 }}>Universal Pool</div>
      <div style={{ fontSize: 12, color: "#15803d", marginBottom: 12 }}>Guaranteed instant start — spike valve + T-45 fall-through.</div>
      {notes.map((n) => <NoteRow key={n.id} n={n} timing={timing} onComplete={onComplete} pool />)}
    </div>
  );
}
function NoteRow({ n, timing, onOpen, onComplete, pool }) {
  const { ml, level } = timing(n);
  const bd = n.score_breakdown;
  return (
    <div style={{ display: "flex", alignItems: "center", gap: 12, padding: "9px 10px", borderRadius: 8, background: LEVEL[level].bg, marginBottom: 7 }}>
      <div style={{ flex: "0 0 auto", minWidth: 64 }}>
        <div style={{ fontSize: 13, fontWeight: 800, color: "#0f172a" }}>{n.id}</div>
        <Pill level={level} />
      </div>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ fontSize: 13, color: "#1e293b", fontWeight: 600 }}>
          {n.doctor_name ? <>{n.doctor_name} · </> : null}{n.specialty} · {n.ehr_system} · {n.sla_tier}h
          {n.paired && <span style={{ marginLeft: 8, fontSize: 10, fontWeight: 700, color: "#7c3aed", background: "#f3e8ff", padding: "1px 7px", borderRadius: 999 }}>PAIRED</span>}
        </div>
        <div style={{ fontSize: 11, color: "#334155", marginTop: 2, fontWeight: 600 }}>
          ⏳ {fmtLeft(ml)} left · expires {fmtFull(n.sla_deadline)}
        </div>
        <div style={{ fontSize: 10.5, color: "#64748b", marginTop: 1 }}>
          sent {fmtTime(n.submitted_at)}{bd && <> · score {n.score} (T{bd.turnaround}/Sp{bd.specialty}/E{bd.ehr}/Z{bd.timezone})</>}{n.reason && n.reason !== "Qualified" && <> · {n.reason}</>}
        </div>
      </div>
      <div style={{ display: "flex", gap: 6, flex: "0 0 auto" }}>
        {!pool && !n.opened && <Btn small variant="secondary" onClick={() => onOpen(n.id)}>Start</Btn>}
        {!pool && n.opened && <span style={{ fontSize: 10, color: "#2563eb", fontWeight: 700, alignSelf: "center" }}>IN PROGRESS</span>}
        <Btn small variant="success" onClick={() => onComplete(n.id)}>Mark done</Btn>
      </div>
    </div>
  );
}
