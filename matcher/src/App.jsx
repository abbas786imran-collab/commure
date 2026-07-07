import { useState } from "react";
import Matcher from "./provider_mds_matcher_fullInterface.jsx";
import LiveQueue from "./live_queue_interface.jsx";

export default function App() {
  const [tab, setTab] = useState("live");   // "live" | "matcher"

  const tabBtn = (id, text) => (
    <button
      onClick={() => setTab(id)}
      style={{
        background: tab === id ? "#0f172a" : "transparent",
        color: tab === id ? "#fff" : "#475569",
        border: "1px solid " + (tab === id ? "#0f172a" : "#cbd5e1"),
        borderRadius: 8, padding: "7px 16px", fontSize: 13, fontWeight: 600, cursor: "pointer",
      }}>
      {text}
    </button>
  );

  return (
    <div style={{ fontFamily: "'Inter',system-ui,-apple-system,sans-serif" }}>
      <div style={{ display: "flex", gap: 8, justifyContent: "center", padding: "16px 16px 0" }}>
        {tabBtn("live", "Live Queue & Watchdog")}
        {tabBtn("matcher", "Greenfield Matcher")}
      </div>
      {tab === "live" ? <LiveQueue /> : <Matcher />}
    </div>
  );
}
