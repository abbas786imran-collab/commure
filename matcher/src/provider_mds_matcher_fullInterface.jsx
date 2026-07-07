import { useState, useCallback, useRef } from "react";
import * as XLSX from "xlsx";

// ─── Constants ───────────────────────────────────────────────────────────────
const SPECIALTIES = [
  "Cardiology","Dermatology","Endocrinology","Family Medicine",
  "Gastroenterology","General Surgery","Internal Medicine",
  "Nephrology","Neurology","Obstetrics & Gynecology","OB/GYN",
  "Oncology","Ophthalmology","Orthopedics","Pediatrics",
  "Primary Care","Psychiatry","Pulmonology","Radiology",
  "Rheumatology","Urgent Care","Urology",
];
const EHR_SYSTEMS = ["Epic","Cerner","Athena","eCW"];
const TIMEZONES = ["EST","CST","MST","PST"];
// Base URL of api_server.py (browser -> API -> MySQL). 5001 avoids macOS AirPlay on 5000.
const API_BASE = "http://localhost:5001";
const SLA_CAPS = { 12: 0.75, 24: 0.85, 48: 0.95 };

// ─── Spike valve ─────────────────────────────────────────────────────────────
// Per the routing spec, a note goes to the Universal Pool when NO MDS qualifies
// OR a volume spike is detected. Spike detection needs a live volume signal that
// this static interface doesn't have, so this is an explicit hook: wire it to
// real telemetry to activate the spike valve. Returns false by default.
function volumeSpikeDetected(/* mdsList, incoming */) {
  return false;
}

// ─── Match Score 1 ───────────────────────────────────────────────────────────
function calcMatchScore1(provider, mds) {
  const slaCap = SLA_CAPS[provider.turnaround_hours] ?? 0.85;
  const afterUtil = (mds.current_notes + 1) / mds.capacity_notes_per_day;
  if (afterUtil > slaCap) return { score: -1, reason: "Exceeds SLA cap", details: {} };

  let turnaround = afterUtil < 0.6 ? 40 : afterUtil <= slaCap ? 30 : 0;
  let specialty = 0, specLabel = "None";
  if (mds.specialty === provider.specialty) { specialty = 30; specLabel = "Primary"; }
  else if (mds.secondary_specialty === provider.specialty || mds.secondary_specialty === "All") { specialty = 18; specLabel = "Secondary"; }

  let ehr = 0, ehrLabel = "None";
  if (mds.ehr_system === provider.ehr_system) { ehr = 20; ehrLabel = "Primary"; }
  else if (mds.secondary_ehr === provider.ehr_system || mds.secondary_ehr === "All") { ehr = 14; ehrLabel = "Secondary"; }

  let tz = 2, tzLabel = "Other";
  const pi = TIMEZONES.indexOf(provider.timezone), mi = TIMEZONES.indexOf(mds.timezone);
  if (pi >= 0 && mi >= 0) {
    const diff = Math.abs(pi - mi);
    if (diff === 0) { tz = 10; tzLabel = "Same"; }
    else if (diff === 1) { tz = 6; tzLabel = "Adjacent"; }
  }

  return {
    score: turnaround + specialty + ehr + tz,
    reason: "Qualified",
    details: { turnaround, specialty, ehr, tz, specLabel, ehrLabel, tzLabel,
      utilBefore: mds.current_notes / mds.capacity_notes_per_day, utilAfter: afterUtil, slaCap },
  };
}

// A universal-pool MDS carries secondary skill "All" and is held in reserve.
function isUniversalPool(m) {
  const v = String(m.universal_pool).trim().toLowerCase();
  return m.universal_pool === true || v === "yes" || v === "true" || v === "1";
}

// ─── Timestamp / deadline helpers (timestamp-driven behavior) ─────────────────
function nowLocalInput(ms) {
  const d = ms != null ? new Date(ms) : new Date();
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}
function noteDeadlineMs(prov, nowMs) {
  const t = prov.uploaded_at ? new Date(prov.uploaded_at).getTime() : nowMs;
  const base = isNaN(t) ? nowMs : t;
  return base + (prov.turnaround_hours || 24) * 3600 * 1000;
}
function classifyUrgency(minsLeft, slaHours) {
  if (minsLeft <= 0) return "Breached";
  if (minsLeft <= 45) return "Critical";                       // T-45 window
  if (minsLeft <= 0.25 * (slaHours || 24) * 60) return "At-risk";
  return "On-time";
}
function fmtLeft(mins) {
  if (mins <= 0) return "OVERDUE";
  const h = Math.floor(mins / 60), m = mins % 60;
  return h > 0 ? `${h}h ${m}m` : `${m}m`;
}
function fmtDeadline(ms) {
  return new Date(ms).toLocaleString([], { month:"short", day:"numeric", hour:"2-digit", minute:"2-digit" });
}
const URG_COLOR = { "Breached":"red", "Critical":"amber", "At-risk":"amber", "On-time":"green" };

// ─── Matching Engine ─────────────────────────────────────────────────────────
function runMatching(providers, mdsList, nowMs) {
  if (nowMs == null) nowMs = Date.now();
  const results = [];
  // Order by soonest DEADLINE (uploaded_at + SLA) first. With no timestamps this
  // reduces exactly to SLA-tier order, so nothing regresses.
  const sorted = [...providers].sort((a, b) => noteDeadlineMs(a, nowMs) - noteDeadlineMs(b, nowMs));
  const mdsLoad = {};
  mdsList.forEach(m => { mdsLoad[m.mds_id] = m.current_notes || 0; });
  // Universal-pool MDS are held OUT of normal routing (the reserved spike valve);
  // a note only reaches the pool when NO regular MDS qualifies.
  const regularMds = mdsList.filter(m => !isUniversalPool(m));

  for (const prov of sorted) {
    const notesCount = prov.batch_sending ? Math.min(prov.avg_notes_per_day, 5) : 1;
    const deadlineMs = noteDeadlineMs(prov, nowMs);
    const minsLeft = Math.round((deadlineMs - nowMs) / 60000);
    const urgency = classifyUrgency(minsLeft, prov.turnaround_hours);
    const tag = { deadline: deadlineMs, minsLeft, urgency };
    const assigned = [];
    for (let n = 0; n < notesCount; n++) {
      // T-45 override: <=45 min to deadline → straight to the Universal Pool for a
      // guaranteed instant start, bypassing scoring (the strategy's own rule).
      if (minsLeft <= 45) {
        assigned.push({ mds_id:"POOL", mds_name:"Universal Pool", score:0, details:{},
          alert:"LEVEL_3", noteIndex:n+1, ...tag,
          reason: minsLeft <= 0 ? "SLA breached — Universal Pool (Level 3)"
                                : "T-45: <45 min to deadline — Universal Pool (Level 3)" });
        continue;
      }
      let bestMds = null, bestResult = null;
      for (const mds of regularMds) {
        const result = calcMatchScore1(prov, { ...mds, current_notes: mdsLoad[mds.mds_id] });
        if (result.score < 0) continue;
        let adjusted = result.score;
        const alreadyAssigned = assigned.filter(a => a.mds_id === mds.mds_id).length;
        if (prov.batch_sending && alreadyAssigned > 0) adjusted -= alreadyAssigned * 15;
        if (!bestResult || adjusted > bestResult.score) {
          bestMds = mds;
          bestResult = { ...result, score: adjusted, rawScore: result.score };
        }
      }
      const spike = volumeSpikeDetected(mdsList);
      if (bestMds && !spike) {
        mdsLoad[bestMds.mds_id] += 1;
        assigned.push({ mds_id: bestMds.mds_id, mds_name: bestMds.mds_name,
          score: bestResult.rawScore ?? bestResult.score, details: bestResult.details,
          reason: bestResult.reason, noteIndex: n + 1, ...tag });
      } else {
        assigned.push({ mds_id: "POOL", mds_name: "Universal Pool", score: 0,
          details: {}, alert: "LEVEL_3", noteIndex: n + 1, ...tag,
          reason: spike
            ? "Volume spike — spike valve → Universal Pool (Level 3)"
            : "No qualified MDS — spike valve → Universal Pool (Level 3)" });
      }
    }
    results.push({ provider: prov, assignments: assigned });
  }
  return results;
}

// ─── Micro Components ────────────────────────────────────────────────────────
const Badge = ({ children, color }) => {
  const bg = { green:"#dcfce7", red:"#fde2e2", amber:"#fef3c7", blue:"#dbeafe", purple:"#ede9fe", gray:"#f1f5f9" };
  const fg = { green:"#166534", red:"#991b1b", amber:"#92400e", blue:"#1e40af", purple:"#5b21b6", gray:"#475569" };
  return <span style={{ display:"inline-block", padding:"2px 8px", borderRadius:4, fontSize:11,
    fontWeight:600, letterSpacing:0.3, background:bg[color]||bg.gray, color:fg[color]||fg.gray }}>{children}</span>;
};

const Sel = ({ value, onChange, options, placeholder, style }) => (
  <select value={value} onChange={e => onChange(e.target.value)}
    style={{ padding:"7px 10px", borderRadius:6, border:"1px solid #d1d5db", fontSize:13, background:"#fff", minWidth:80, ...style }}>
    {placeholder && <option value="">{placeholder}</option>}
    {options.map(o => <option key={o} value={o}>{o}</option>)}
  </select>
);

const Inp = ({ value, onChange, type="text", placeholder, style }) => (
  <input type={type} value={value} onChange={e => onChange(e.target.value)} placeholder={placeholder}
    style={{ padding:"7px 10px", borderRadius:6, border:"1px solid #d1d5db", fontSize:13, width:"100%", boxSizing:"border-box", ...style }} />
);

const Btn = ({ children, onClick, variant="primary", style, disabled }) => {
  const vars = {
    primary:{ background:"#2563eb", color:"#fff" },
    secondary:{ background:"#f1f5f9", color:"#334155", border:"1px solid #cbd5e1" },
    danger:{ background:"#fde2e2", color:"#991b1b" },
    success:{ background:"#dcfce7", color:"#166534" },
    warning:{ background:"#fef3c7", color:"#92400e" },
  };
  return <button onClick={onClick} disabled={disabled} style={{ padding:"8px 16px", borderRadius:6,
    fontWeight:600, fontSize:13, cursor:disabled?"not-allowed":"pointer", border:"none",
    transition:"all .15s", opacity:disabled?0.5:1, ...vars[variant], ...style }}>{children}</button>;
};

const SourceDot = ({ source }) => (
  <span title={source === "excel" ? "From Excel" : "Manual entry"} style={{
    display:"inline-block", width:8, height:8, borderRadius:"50%", marginRight:6,
    background: source === "excel" ? "#2563eb" : "#8b5cf6",
  }} />
);

// ─── Main App ────────────────────────────────────────────────────────────────
export default function App() {
  const [providers, setProviders] = useState([]);
  const [mdsList, setMdsList] = useState([]);
  const [results, setResults] = useState(null);
  const [expandedRow, setExpandedRow] = useState(null);
  const [error, setError] = useState("");
  const [toast, setToast] = useState("");
  const [showConfirmReset, setShowConfirmReset] = useState(false);
  const [activeTab, setActiveTab] = useState("providers");
  const [simNow, setSimNow] = useState(nowLocalInput());
  const provFileRef = useRef();
  const mdsFileRef = useRef();

  const showToast = (msg) => { setToast(msg); setTimeout(() => setToast(""), 3000); };

  // ─── Excel Upload (APPENDS to existing data) ──────────────────────────
  const parseExcel = useCallback((file, type) => {
    const reader = new FileReader();
    reader.onload = (e) => {
      try {
        const wb = XLSX.read(e.target.result, { type:"array" });
        const data = XLSX.utils.sheet_to_json(wb.Sheets[wb.SheetNames[0]]);
        if (!data.length) { setError("Empty spreadsheet"); return; }

        if (type === "provider") {
          const parsed = data.map((r, i) => ({
            _source: "excel", _id: `xp_${Date.now()}_${i}`,
            provider_id: r.provider_id ?? r.Provider_ID ?? `P${i+1}`,
            provider_name: r.provider_name ?? r.Provider_Name ?? r.name ?? "",
            specialty: r.specialty ?? r.Specialty ?? "",
            ehr_system: r.ehr_system ?? r.EHR_System ?? r.EHR ?? "",
            turnaround_hours: Number(r.turnaround_hours ?? r.Turnaround_Hours ?? r.TAT ?? 24),
            batch_sending: String(r.batch_sending ?? r.Batch_Sending ?? "false").toLowerCase() === "batch"
              || String(r.batch_sending ?? r.Batch_Sending ?? "false").toLowerCase() === "true"
              || r.batch_sending === 1 || r.batch_sending === true,
            avg_notes_per_day: Number(r.avg_notes_per_day ?? r.Avg_Notes ?? r.avg_notes_per_day ?? 12),
            timezone: r.timezone ?? r.Timezone ?? r.time_zone ?? "EST",
            uploaded_at: r.uploaded_at ?? r.Uploaded_At ?? r.timestamp ?? r.Timestamp ?? "",
          }));
          setProviders(prev => [...prev, ...parsed]);
          showToast(`Added ${parsed.length} providers from Excel`);
        } else {
          const parsed = data.map((r, i) => ({
            _source: "excel", _id: `xm_${Date.now()}_${i}`,
            mds_id: r.mds_id ?? r.MDS_ID ?? `M${i+1}`,
            mds_name: r.mds_name ?? r.MDS_Name ?? r.name ?? "",
            specialty: r.specialty ?? r.Specialty ?? r.primary_specialty ?? "",
            secondary_specialty: r.secondary_specialty ?? r.Secondary_Specialty ?? "",
            ehr_system: r.ehr_system ?? r.EHR_System ?? r.EHR ?? r.primary_ehr ?? "",
            secondary_ehr: r.secondary_ehr ?? r.Secondary_EHR ?? "",
            capacity_notes_per_day: Number(r.capacity_notes_per_day ?? r.Capacity ?? 30),
            current_notes: Number(r.current_notes ?? r.Current_Notes ?? 0),
            universal_pool: String(r.universal_pool ?? r.Universal_Pool ?? "").trim().toLowerCase() === "yes",
            timezone: r.timezone ?? r.Timezone ?? r.time_zone ?? "EST",
          }));
          setMdsList(prev => [...prev, ...parsed]);
          showToast(`Added ${parsed.length} MDS from Excel`);
        }
        setError("");
        setResults(null);
      } catch (err) { setError("Parse error: " + err.message); }
    };
    reader.readAsArrayBuffer(file);
  }, []);

  // ─── Manual Add ────────────────────────────────────────────────────────
  const addProvider = () => {
    setProviders(p => [...p, { _source:"manual", _id:`mp_${Date.now()}`,
      provider_id:`P${String(p.length+1).padStart(3,"0")}`, provider_name:"", specialty:"",
      ehr_system:"", turnaround_hours:24, batch_sending:false, avg_notes_per_day:12, timezone:"EST",
      uploaded_at: simNow }]);
    setResults(null);
  };
  const addMds = () => {
    setMdsList(m => [...m, { _source:"manual", _id:`mm_${Date.now()}`,
      mds_id:`M${String(m.length+1).padStart(3,"0")}`, mds_name:"", specialty:"",
      secondary_specialty:"", ehr_system:"", secondary_ehr:"",
      capacity_notes_per_day:30, current_notes:0, universal_pool:false, timezone:"EST" }]);
    setResults(null);
  };
  const updateProvider = (i, field, val) => { setProviders(p => p.map((x,j) => j===i ? {...x,[field]:val} : x)); setResults(null); };
  const updateMds = (i, field, val) => { setMdsList(m => m.map((x,j) => j===i ? {...x,[field]:val} : x)); setResults(null); };
  const removeProvider = (i) => { setProviders(p => p.filter((_,j) => j!==i)); setResults(null); };
  const removeMds = (i) => { setMdsList(m => m.filter((_,j) => j!==i)); setResults(null); };

  // ─── Reset ─────────────────────────────────────────────────────────────
  const resetAll = () => {
    setProviders([]); setMdsList([]); setResults(null); setError("");
    setShowConfirmReset(false); setExpandedRow(null);
    if (provFileRef.current) provFileRef.current.value = "";
    if (mdsFileRef.current) mdsFileRef.current.value = "";
    showToast("All data cleared — starting fresh");
  };

  // ─── Run & Export ──────────────────────────────────────────────────────
  const handleMatch = () => {
    if (!providers.length || !mdsList.length) { setError("Need at least one provider and one MDS"); return; }
    setError("");
    const nowMs = simNow ? new Date(simNow).getTime() : Date.now();
    setResults(runMatching(providers, mdsList, nowMs));
  };

  const exportResults = () => {
    if (!results) return;
    const rows = [];
    results.forEach(r => r.assignments.forEach(a => {
      rows.push({
        Source: r.provider._source === "excel" ? "Excel" : "Manual",
        Provider_ID: r.provider.provider_id, Provider_Name: r.provider.provider_name,
        Specialty: r.provider.specialty, EHR: r.provider.ehr_system,
        SLA_Hours: r.provider.turnaround_hours, Batch: r.provider.batch_sending ? "Yes" : "No",
        Uploaded_At: r.provider.uploaded_at || "",
        Deadline: a.deadline ? new Date(a.deadline).toISOString() : "",
        Mins_Left: a.minsLeft != null ? a.minsLeft : "", Urgency: a.urgency || "",
        Note: `${a.noteIndex}/${r.assignments.length}`,
        MDS_ID: a.mds_id, MDS_Name: a.mds_name, Score: a.score,
        Turnaround_Pts: a.details.turnaround ?? "", Specialty_Pts: a.details.specialty ?? "",
        EHR_Pts: a.details.ehr ?? "", TZ_Pts: a.details.tz ?? "",
        Spec_Match: a.details.specLabel ?? "", EHR_Match: a.details.ehrLabel ?? "",
        Util_After: a.details.utilAfter != null ? (a.details.utilAfter*100).toFixed(1)+"%" : "", Status: a.reason,
      });
    }));
    const ws = XLSX.utils.json_to_sheet(rows);
    const wb = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(wb, ws, "Match Results");
    const summary = [];
    const mdsAssigned = {};
    results.forEach(r => r.assignments.forEach(a => {
      if (a.mds_id !== "POOL") mdsAssigned[a.mds_id] = (mdsAssigned[a.mds_id]||0)+1;
    }));
    mdsList.forEach(m => {
      const na = mdsAssigned[m.mds_id]||0;
      summary.push({ MDS_ID:m.mds_id, MDS_Name:m.mds_name, Source:m._source==="excel"?"Excel":"Manual",
        Capacity:m.capacity_notes_per_day, Existing:m.current_notes, New_Assigned:na,
        Total:m.current_notes+na, Utilization:((m.current_notes+na)/m.capacity_notes_per_day*100).toFixed(1)+"%" });
    });
    XLSX.utils.book_append_sheet(wb, XLSX.utils.json_to_sheet(summary), "MDS Load");
    XLSX.writeFile(wb, "match_results.xlsx");
  };

  // ─── Sample Data ───────────────────────────────────────────────────────
  const loadSample = () => {
    setProviders([
      { _source:"excel", _id:"sp1", provider_id:"P001", provider_name:"Dr. Adams", specialty:"Cardiology", ehr_system:"Epic", turnaround_hours:12, batch_sending:true, avg_notes_per_day:15, timezone:"EST", uploaded_at: nowLocalInput(Date.now() - 11.6*3600*1000) },
      { _source:"excel", _id:"sp2", provider_id:"P002", provider_name:"Dr. Brown", specialty:"Neurology", ehr_system:"Cerner", turnaround_hours:24, batch_sending:false, avg_notes_per_day:8, timezone:"CST", uploaded_at: nowLocalInput(Date.now() - 20*3600*1000) },
      { _source:"excel", _id:"sp3", provider_id:"P003", provider_name:"Dr. Carter", specialty:"Orthopedics", ehr_system:"Epic", turnaround_hours:48, batch_sending:true, avg_notes_per_day:12, timezone:"EST", uploaded_at: nowLocalInput(Date.now()) },
      { _source:"manual", _id:"sp4", provider_id:"P004", provider_name:"Dr. Diaz", specialty:"Pediatrics", ehr_system:"Athena", turnaround_hours:12, batch_sending:false, avg_notes_per_day:10, timezone:"PST", uploaded_at: nowLocalInput(Date.now() - 13*3600*1000) },
    ]);
    setMdsList([
      { _source:"excel", _id:"sm1", mds_id:"M001", mds_name:"Alex", specialty:"Cardiology", secondary_specialty:"Internal Medicine", ehr_system:"Epic", secondary_ehr:"Cerner", capacity_notes_per_day:40, current_notes:10, timezone:"EST" },
      { _source:"excel", _id:"sm2", mds_id:"M002", mds_name:"Bailey", specialty:"Neurology", secondary_specialty:"", ehr_system:"Cerner", secondary_ehr:"Epic", capacity_notes_per_day:25, current_notes:5, timezone:"CST" },
      { _source:"excel", _id:"sm3", mds_id:"M003", mds_name:"Casey", specialty:"Orthopedics", secondary_specialty:"", ehr_system:"Epic", secondary_ehr:"", capacity_notes_per_day:30, current_notes:8, timezone:"EST" },
      { _source:"manual", _id:"sm4", mds_id:"M004", mds_name:"Drew", specialty:"Pediatrics", secondary_specialty:"Family Medicine", ehr_system:"Athena", secondary_ehr:"", capacity_notes_per_day:20, current_notes:2, timezone:"PST" },
    ]);
    setResults(null);
    showToast("Sample data loaded (mix of Excel + Manual)");
  };

  // ─── Load from MySQL (via api_server.py) ───────────────────────────────
  const loadFromDb = async () => {
    try {
      showToast("Loading from database…");
      const [pRes, mRes] = await Promise.all([
        fetch(`${API_BASE}/api/providers`),
        fetch(`${API_BASE}/api/mds`),
      ]);
      if (!pRes.ok || !mRes.ok) throw new Error("API returned an error");
      const [pData, mData] = [await pRes.json(), await mRes.json()];
      setProviders(pData.map((p, i) => ({ ...p, _source: "db", _id: `db_p_${i}` })));
      setMdsList(mData.map((m, i) => ({ ...m, _source: "db", _id: `db_m_${i}` })));
      setResults(null); setError("");
      showToast(`Loaded ${pData.length} providers + ${mData.length} MDS from database`);
    } catch (err) {
      setError(`Could not reach the API at ${API_BASE}. Is api_server.py running? (${err.message})`);
    }
  };

  // ─── Counts ────────────────────────────────────────────────────────────
  const provExcel = providers.filter(p => p._source==="excel").length;
  const provManual = providers.filter(p => p._source==="manual").length;
  const mdsExcel = mdsList.filter(m => m._source==="excel").length;
  const mdsManual = mdsList.filter(m => m._source==="manual").length;
  const hasData = providers.length > 0 || mdsList.length > 0;

  // ─── Styles ────────────────────────────────────────────────────────────
  const card = { background:"#fff", borderRadius:10, border:"1px solid #e2e8f0", padding:20, marginBottom:16 };
  const th = { textAlign:"left", padding:"8px 10px", fontSize:11, fontWeight:700, color:"#64748b",
    textTransform:"uppercase", letterSpacing:0.5, borderBottom:"2px solid #e2e8f0", whiteSpace:"nowrap" };
  const td = { padding:"6px 10px", fontSize:13, borderBottom:"1px solid #f1f5f9", verticalAlign:"middle" };

  return (
    <div style={{ fontFamily:"'Inter',system-ui,-apple-system,sans-serif", maxWidth:1100, margin:"0 auto", padding:"24px 16px", color:"#1e293b" }}>

      {/* ─── Toast ──────────────────────────────────────────────────── */}
      {toast && <div style={{ position:"fixed", top:16, left:"50%", transform:"translateX(-50%)", zIndex:999,
        background:"#0f172a", color:"#fff", padding:"10px 24px", borderRadius:8, fontSize:13, fontWeight:600,
        boxShadow:"0 4px 20px rgba(0,0,0,.2)", animation:"fadeIn .2s" }}>{toast}</div>}

      {/* ─── Header ─────────────────────────────────────────────────── */}
      <div style={{ display:"flex", alignItems:"center", justifyContent:"space-between", marginBottom:20, flexWrap:"wrap", gap:8 }}>
        <div>
          <div style={{ fontSize:11, fontWeight:600, color:"#2563eb", textTransform:"uppercase", letterSpacing:1.5 }}>Commure AI Scribe</div>
          <h1 style={{ fontSize:20, fontWeight:800, margin:0, color:"#0f172a" }}>Provider → MDS Matcher</h1>
        </div>
        <div style={{ display:"flex", gap:8, flexWrap:"wrap", alignItems:"flex-end" }}>
          <label style={{ display:"flex", flexDirection:"column", gap:2 }}>
            <span style={{ fontSize:9, fontWeight:700, color:"#64748b", textTransform:"uppercase", letterSpacing:.5 }}>Current time (clock)</span>
            <input type="datetime-local" value={simNow} onChange={e => setSimNow(e.target.value)}
              style={{ padding:"7px 8px", borderRadius:6, border:"1px solid #d1d5db", fontSize:12 }} />
          </label>
          <Btn variant="secondary" onClick={loadSample}>Load Sample</Btn>
          <Btn variant="secondary" onClick={loadFromDb}>Load from Database</Btn>
          {hasData && <Btn variant="warning" onClick={() => setShowConfirmReset(true)}>Reset All Data</Btn>}
          <Btn onClick={handleMatch} disabled={!providers.length || !mdsList.length}>Run Match Score 1</Btn>
        </div>
      </div>

      {error && <div style={{ ...card, background:"#fef2f2", border:"1px solid #fca5a5", color:"#991b1b", fontSize:13 }}>{error}</div>}

      {/* ─── Reset Confirmation Modal ────────────────────────────────── */}
      {showConfirmReset && (
        <div style={{ position:"fixed", inset:0, background:"rgba(0,0,0,.4)", zIndex:1000,
          display:"flex", alignItems:"center", justifyContent:"center" }}
          onClick={() => setShowConfirmReset(false)}>
          <div onClick={e => e.stopPropagation()} style={{ background:"#fff", borderRadius:12, padding:28, maxWidth:400, width:"90%", boxShadow:"0 8px 40px rgba(0,0,0,.2)" }}>
            <div style={{ fontSize:17, fontWeight:700, marginBottom:8, color:"#0f172a" }}>Forget all data?</div>
            <p style={{ color:"#64748b", fontSize:13, margin:"0 0 6px" }}>
              This will permanently clear all {providers.length} providers and {mdsList.length} MDS entries, including data from Excel uploads and manual entries.
            </p>
            <p style={{ color:"#64748b", fontSize:13, margin:"0 0 20px" }}>You'll start with a blank workspace.</p>
            <div style={{ display:"flex", gap:10, justifyContent:"flex-end" }}>
              <Btn variant="secondary" onClick={() => setShowConfirmReset(false)}>Cancel</Btn>
              <Btn variant="danger" onClick={resetAll}>Yes, forget everything</Btn>
            </div>
          </div>
        </div>
      )}

      {/* ─── Data Summary Strip ──────────────────────────────────────── */}
      {hasData && (
        <div style={{ display:"flex", gap:12, marginBottom:16, flexWrap:"wrap" }}>
          <div style={{ flex:1, minWidth:200, background:"#f0f4ff", borderRadius:8, padding:"12px 16px",
            display:"flex", alignItems:"center", justifyContent:"space-between" }}>
            <div>
              <div style={{ fontSize:11, fontWeight:700, color:"#64748b", textTransform:"uppercase", letterSpacing:.5 }}>Providers</div>
              <div style={{ fontSize:20, fontWeight:800, color:"#1e40af" }}>{providers.length}</div>
            </div>
            <div style={{ textAlign:"right", fontSize:11, color:"#64748b" }}>
              {provExcel > 0 && <div><span style={{ display:"inline-block", width:7, height:7, borderRadius:"50%", background:"#2563eb", marginRight:4 }}/>Excel: {provExcel}</div>}
              {provManual > 0 && <div><span style={{ display:"inline-block", width:7, height:7, borderRadius:"50%", background:"#8b5cf6", marginRight:4 }}/>Manual: {provManual}</div>}
            </div>
          </div>
          <div style={{ flex:1, minWidth:200, background:"#f0fdf4", borderRadius:8, padding:"12px 16px",
            display:"flex", alignItems:"center", justifyContent:"space-between" }}>
            <div>
              <div style={{ fontSize:11, fontWeight:700, color:"#64748b", textTransform:"uppercase", letterSpacing:.5 }}>MDS</div>
              <div style={{ fontSize:20, fontWeight:800, color:"#166534" }}>{mdsList.length}</div>
            </div>
            <div style={{ textAlign:"right", fontSize:11, color:"#64748b" }}>
              {mdsExcel > 0 && <div><span style={{ display:"inline-block", width:7, height:7, borderRadius:"50%", background:"#2563eb", marginRight:4 }}/>Excel: {mdsExcel}</div>}
              {mdsManual > 0 && <div><span style={{ display:"inline-block", width:7, height:7, borderRadius:"50%", background:"#8b5cf6", marginRight:4 }}/>Manual: {mdsManual}</div>}
            </div>
          </div>
        </div>
      )}

      {/* ─── Upload Strip (always visible) ───────────────────────────── */}
      <div style={{ display:"grid", gridTemplateColumns:"1fr 1fr", gap:12, marginBottom:16 }}>
        <div style={{ ...card, padding:14, marginBottom:0, background:"#fafbff", borderStyle:"dashed" }}>
          <div style={{ fontSize:12, fontWeight:700, color:"#1e40af", marginBottom:6, display:"flex", alignItems:"center", gap:6 }}>
            <span style={{ fontSize:16 }}>📤</span> Upload Providers Excel
          </div>
          <input ref={provFileRef} type="file" accept=".xlsx,.xls,.csv" style={{ fontSize:12, width:"100%" }}
            onChange={e => { if(e.target.files[0]) parseExcel(e.target.files[0],"provider"); e.target.value=""; }} />
          <div style={{ fontSize:11, color:"#94a3b8", marginTop:4 }}>Appends to existing data. Columns: provider_id, provider_name, specialty, ehr_system, turnaround_hours, batch_sending, avg_notes_per_day</div>
        </div>
        <div style={{ ...card, padding:14, marginBottom:0, background:"#f8fdf9", borderStyle:"dashed" }}>
          <div style={{ fontSize:12, fontWeight:700, color:"#166534", marginBottom:6, display:"flex", alignItems:"center", gap:6 }}>
            <span style={{ fontSize:16 }}>📤</span> Upload MDS Excel
          </div>
          <input ref={mdsFileRef} type="file" accept=".xlsx,.xls,.csv" style={{ fontSize:12, width:"100%" }}
            onChange={e => { if(e.target.files[0]) parseExcel(e.target.files[0],"mds"); e.target.value=""; }} />
          <div style={{ fontSize:11, color:"#94a3b8", marginTop:4 }}>Appends to existing data. Columns: mds_id, mds_name, specialty, ehr_system, capacity_notes_per_day, secondary_specialty, secondary_ehr, current_notes</div>
        </div>
      </div>

      {/* ─── Tab Switcher ────────────────────────────────────────────── */}
      <div style={{ display:"flex", gap:0, marginBottom:0 }}>
        {[
          { key:"providers", label:"Providers", count:providers.length, color:"#2563eb" },
          { key:"mds", label:"MDS", count:mdsList.length, color:"#059669" },
        ].map(t => (
          <button key={t.key} onClick={() => setActiveTab(t.key)}
            style={{ padding:"10px 20px", fontSize:13, fontWeight:600, cursor:"pointer",
              border:"1px solid #e2e8f0", borderBottom: activeTab===t.key ? "2px solid "+t.color : "1px solid #e2e8f0",
              background: activeTab===t.key ? "#fff" : "#f8fafc", color: activeTab===t.key ? t.color : "#64748b",
              borderRadius: t.key==="providers" ? "8px 0 0 0" : "0 8px 0 0",
              marginBottom:-1, position:"relative", zIndex: activeTab===t.key ? 2 : 1 }}>
            {t.label} <span style={{ background:activeTab===t.key ? t.color+"18" : "#f1f5f9",
              padding:"1px 7px", borderRadius:10, fontSize:11, marginLeft:4 }}>{t.count}</span>
          </button>
        ))}
      </div>

      {/* ─── PROVIDERS TAB ───────────────────────────────────────────── */}
      {activeTab === "providers" && (
        <div style={{ ...card, borderTopLeftRadius:0, overflowX:"auto" }}>
          <div style={{ display:"flex", justifyContent:"space-between", alignItems:"center", marginBottom:12 }}>
            <div style={{ fontSize:12, color:"#64748b" }}>
              <SourceDot source="excel" /><span style={{ marginRight:12 }}>Excel</span>
              <SourceDot source="manual" /><span>Manual</span>
            </div>
            <Btn variant="success" onClick={addProvider}>+ Add Provider Manually</Btn>
          </div>
          {providers.length === 0 ? (
            <p style={{ color:"#94a3b8", fontSize:13, textAlign:"center", padding:24 }}>No providers yet. Upload an Excel file above or add manually.</p>
          ) : (
            <table style={{ width:"100%", borderCollapse:"collapse" }}>
              <thead><tr>
                <th style={{...th,width:16}}></th>
                <th style={th}>ID</th><th style={th}>Name</th><th style={th}>Specialty</th>
                <th style={th}>EHR</th><th style={th}>TAT</th><th style={th}>Batch</th>
                <th style={th}>Notes/Day</th><th style={th}>TZ</th><th style={th}>Uploaded</th><th style={th}></th>
              </tr></thead>
              <tbody>{providers.map((p, i) => (
                <tr key={p._id} style={{ background: p._source==="manual" ? "#faf5ff08" : "transparent" }}>
                  <td style={td}><SourceDot source={p._source} /></td>
                  <td style={td}><Inp value={p.provider_id} onChange={v => updateProvider(i,"provider_id",v)} style={{ width:65 }} /></td>
                  <td style={td}><Inp value={p.provider_name} onChange={v => updateProvider(i,"provider_name",v)} style={{ width:110 }} /></td>
                  <td style={td}><Sel value={p.specialty} onChange={v => updateProvider(i,"specialty",v)} options={SPECIALTIES} placeholder="Select..." /></td>
                  <td style={td}><Sel value={p.ehr_system} onChange={v => updateProvider(i,"ehr_system",v)} options={EHR_SYSTEMS} placeholder="Select..." /></td>
                  <td style={td}><Sel value={String(p.turnaround_hours)} onChange={v => updateProvider(i,"turnaround_hours",Number(v))} options={["12","24","48"]} /></td>
                  <td style={td}><input type="checkbox" checked={p.batch_sending} onChange={e => updateProvider(i,"batch_sending",e.target.checked)} /></td>
                  <td style={td}><Inp type="number" value={p.avg_notes_per_day} onChange={v => updateProvider(i,"avg_notes_per_day",Number(v))} style={{ width:60 }} /></td>
                  <td style={td}><Sel value={p.timezone} onChange={v => updateProvider(i,"timezone",v)} options={TIMEZONES} /></td>
                  <td style={td}><input type="datetime-local" value={p.uploaded_at||""} onChange={e => updateProvider(i,"uploaded_at",e.target.value)} style={{ padding:"6px 8px", borderRadius:6, border:"1px solid #d1d5db", fontSize:12 }} /></td>
                  <td style={td}><Btn variant="danger" onClick={() => removeProvider(i)} style={{ padding:"4px 8px", fontSize:11 }}>✕</Btn></td>
                </tr>
              ))}</tbody>
            </table>
          )}
        </div>
      )}

      {/* ─── MDS TAB ─────────────────────────────────────────────────── */}
      {activeTab === "mds" && (
        <div style={{ ...card, borderTopLeftRadius:activeTab==="mds"?8:0, borderTopRightRadius:0, overflowX:"auto" }}>
          <div style={{ display:"flex", justifyContent:"space-between", alignItems:"center", marginBottom:12 }}>
            <div style={{ fontSize:12, color:"#64748b" }}>
              <SourceDot source="excel" /><span style={{ marginRight:12 }}>Excel</span>
              <SourceDot source="manual" /><span>Manual</span>
            </div>
            <Btn variant="success" onClick={addMds}>+ Add MDS Manually</Btn>
          </div>
          {mdsList.length === 0 ? (
            <p style={{ color:"#94a3b8", fontSize:13, textAlign:"center", padding:24 }}>No MDS entries yet. Upload an Excel file above or add manually.</p>
          ) : (
            <table style={{ width:"100%", borderCollapse:"collapse" }}>
              <thead><tr>
                <th style={{...th,width:16}}></th>
                <th style={th}>ID</th><th style={th}>Name</th><th style={th}>Specialty 1</th>
                <th style={th}>Specialty 2</th><th style={th}>EHR 1</th><th style={th}>EHR 2</th>
                <th style={th}>Cap/Day</th><th style={th}>Current</th><th style={th}>TZ</th><th style={th}></th>
              </tr></thead>
              <tbody>{mdsList.map((m, i) => (
                <tr key={m._id} style={{ background: m._source==="manual" ? "#faf5ff08" : "transparent" }}>
                  <td style={td}><SourceDot source={m._source} /></td>
                  <td style={td}><Inp value={m.mds_id} onChange={v => updateMds(i,"mds_id",v)} style={{ width:65 }} /></td>
                  <td style={td}><Inp value={m.mds_name} onChange={v => updateMds(i,"mds_name",v)} style={{ width:100 }} /></td>
                  <td style={td}><Sel value={m.specialty} onChange={v => updateMds(i,"specialty",v)} options={SPECIALTIES} placeholder="Select..." /></td>
                  <td style={td}><Sel value={m.secondary_specialty} onChange={v => updateMds(i,"secondary_specialty",v)} options={["", ...SPECIALTIES]} placeholder="None" /></td>
                  <td style={td}><Sel value={m.ehr_system} onChange={v => updateMds(i,"ehr_system",v)} options={EHR_SYSTEMS} placeholder="Select..." /></td>
                  <td style={td}><Sel value={m.secondary_ehr} onChange={v => updateMds(i,"secondary_ehr",v)} options={["", ...EHR_SYSTEMS]} placeholder="None" /></td>
                  <td style={td}><Inp type="number" value={m.capacity_notes_per_day} onChange={v => updateMds(i,"capacity_notes_per_day",Number(v))} style={{ width:55 }} /></td>
                  <td style={td}><Inp type="number" value={m.current_notes} onChange={v => updateMds(i,"current_notes",Number(v))} style={{ width:55 }} /></td>
                  <td style={td}><Sel value={m.timezone} onChange={v => updateMds(i,"timezone",v)} options={TIMEZONES} /></td>
                  <td style={td}><Btn variant="danger" onClick={() => removeMds(i)} style={{ padding:"4px 8px", fontSize:11 }}>✕</Btn></td>
                </tr>
              ))}</tbody>
            </table>
          )}
        </div>
      )}

      {/* ─── RESULTS ─────────────────────────────────────────────────── */}
      {results && (
        <div style={{ ...card, border:"2px solid #2563eb", marginTop:8 }}>
          <div style={{ display:"flex", justifyContent:"space-between", alignItems:"center", marginBottom:16, flexWrap:"wrap", gap:8 }}>
            <div style={{ fontSize:15, fontWeight:700, display:"flex", alignItems:"center", gap:8 }}>
              <span style={{ fontSize:18 }}>📋</span> Match Results
              <Badge color="blue">{results.reduce((s,r) => s+r.assignments.length, 0)} assignments</Badge>
              {results.some(r => r.assignments.some(a => a.mds_id==="POOL")) &&
                <Badge color="amber">{results.reduce((s,r) => s+r.assignments.filter(a => a.mds_id==="POOL").length, 0)} → pool</Badge>}
            </div>
            <Btn variant="success" onClick={exportResults}>⬇ Export to Excel</Btn>
          </div>

          {/* Summary cards */}
          {(() => {
            const total = results.reduce((s,r) => s+r.assignments.length, 0);
            const pooled = results.reduce((s,r) => s+r.assignments.filter(a => a.mds_id==="POOL").length, 0);
            const atRisk = results.reduce((s,r) => s+r.assignments.filter(a => a.urgency==="At-risk").length, 0);
            const critical = results.reduce((s,r) => s+r.assignments.filter(a => a.urgency==="Critical" || a.urgency==="Breached").length, 0);
            const avgScore = total-pooled > 0
              ? (results.reduce((s,r) => s+r.assignments.filter(a => a.mds_id!=="POOL").reduce((ss,a) => ss+a.score,0),0)/(total-pooled)).toFixed(1) : 0;
            return (
              <div style={{ display:"flex", gap:12, marginBottom:16, flexWrap:"wrap" }}>
                {[
                  { label:"Total Assignments", value:total, color:"#2563eb" },
                  { label:"Avg Match Score", value:`${avgScore}/100`, color:"#059669" },
                  { label:"Pool Fallbacks", value:pooled, color:pooled>0?"#d97706":"#059669" },
                  { label:"At-risk / Critical", value:`${atRisk} / ${critical}`, color:critical>0?"#dc2626":atRisk>0?"#d97706":"#059669" },
                  { label:"Providers Matched", value:results.length, color:"#7c3aed" },
                ].map((s,i) => (
                  <div key={i} style={{ flex:1, minWidth:110, background:"#f8fafc", borderRadius:8, padding:"12px 16px", textAlign:"center" }}>
                    <div style={{ fontSize:20, fontWeight:800, color:s.color }}>{s.value}</div>
                    <div style={{ fontSize:10, color:"#64748b", fontWeight:600, textTransform:"uppercase", letterSpacing:.5 }}>{s.label}</div>
                  </div>
                ))}
              </div>
            );
          })()}

          <div style={{ overflowX:"auto" }}>
          <table style={{ width:"100%", borderCollapse:"collapse" }}>
            <thead><tr>
              <th style={{...th,width:16}}></th>
              <th style={th}>Provider</th><th style={th}>SLA</th><th style={th}>Note#</th>
              <th style={th}>Matched MDS</th><th style={th}>Score</th>
              <th style={th}>Turnaround</th><th style={th}>Specialty</th>
              <th style={th}>EHR</th><th style={th}>TZ</th><th style={th}>Deadline</th><th style={th}>Left</th><th style={th}>Status</th>
            </tr></thead>
            <tbody>{results.map((r, ri) => r.assignments.map((a, ai) => (
              <tr key={`${ri}-${ai}`}
                style={{ cursor:"pointer", background: a.urgency==="Breached" ? "#fef2f2" : a.mds_id==="POOL" ? "#fffbeb" : expandedRow===`${ri}-${ai}` ? "#f0f9ff" : "transparent" }}
                onClick={() => setExpandedRow(expandedRow===`${ri}-${ai}` ? null : `${ri}-${ai}`)}>
                <td style={td}><SourceDot source={r.provider._source} /></td>
                <td style={td}>
                  <div style={{ fontWeight:600, fontSize:13 }}>{r.provider.provider_name || r.provider.provider_id}</div>
                  <div style={{ fontSize:11, color:"#94a3b8" }}>{r.provider.specialty} · {r.provider.ehr_system}</div>
                </td>
                <td style={td}><Badge color={r.provider.turnaround_hours===12?"red":r.provider.turnaround_hours===24?"amber":"green"}>{r.provider.turnaround_hours}h</Badge></td>
                <td style={td}><span style={{ fontSize:12, color:"#64748b" }}>{a.noteIndex}/{r.assignments.length}</span></td>
                <td style={td}>
                  <div style={{ fontWeight:600 }}>{a.mds_name}</div>
                  {a.mds_id!=="POOL" && <div style={{ fontSize:11, color:"#94a3b8" }}>{a.mds_id}</div>}
                </td>
                <td style={td}>
                  <span style={{ fontWeight:800, fontSize:16, color: a.score>=80?"#059669":a.score>=50?"#d97706":"#dc2626" }}>{a.score}</span>
                  <span style={{ fontSize:11, color:"#94a3b8" }}>/100</span>
                </td>
                <td style={td}>{a.details.turnaround!=null ? <span style={{ fontWeight:600 }}>{a.details.turnaround}<span style={{ color:"#94a3b8", fontWeight:400 }}>/40</span></span> : "—"}</td>
                <td style={td}>{a.details.specialty!=null ? <span>{a.details.specialty}<span style={{ color:"#94a3b8" }}>/30</span> <span style={{ fontSize:10, color:"#64748b" }}>{a.details.specLabel}</span></span> : "—"}</td>
                <td style={td}>{a.details.ehr!=null ? <span>{a.details.ehr}<span style={{ color:"#94a3b8" }}>/20</span> <span style={{ fontSize:10, color:"#64748b" }}>{a.details.ehrLabel}</span></span> : "—"}</td>
                <td style={td}>{a.details.tz!=null ? <span>{a.details.tz}<span style={{ color:"#94a3b8" }}>/10</span></span> : "—"}</td>
                <td style={td}><span style={{ fontSize:12, color:"#64748b" }}>{a.deadline ? fmtDeadline(a.deadline) : "—"}</span></td>
                <td style={td}>{a.minsLeft!=null ? <Badge color={URG_COLOR[a.urgency]||"gray"}>{fmtLeft(a.minsLeft)}</Badge> : "—"}</td>
                <td style={td}>
                  <Badge color={a.mds_id==="POOL"?"amber":a.score>=70?"green":"blue"}>
                    {a.mds_id==="POOL"?"Pool":a.score>=70?"Strong":"Matched"}
                  </Badge>
                </td>
              </tr>
            )))}</tbody>
          </table>
          </div>

          <div style={{ marginTop:16, padding:"12px 16px", background:"#f8fafc", borderRadius:8, fontSize:12, color:"#64748b" }}>
            <span style={{ fontWeight:700, marginRight:8 }}>Scoring:</span>
            Turnaround Safety (40) — under 60% util = 40, 60%–cap = 30 ·
            Specialty (30) — primary = 30, secondary = 18 ·
            EHR (20) — primary = 20, secondary = 14 ·
            Time Zone (10) — same = 10, adjacent = 6, other = 2 ·
            <span style={{ fontWeight:600 }}> SLA Gate:</span> 12h→75%, 24h→85%, 48h→95% max utilization
          </div>
        </div>
      )}
    </div>
  );
}
