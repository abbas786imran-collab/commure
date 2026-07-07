# Deliverable 3 — verification (pseudocode ↔ flowchart ↔ code)

This pass focused entirely on Deliverable 3 (the matching-algorithm prototype)
and on the interactive requirements you listed. Everything below was run and
verified against the real dataset loaded in MySQL (600 providers, 500 MDS).

## 1. Deliverable 3 requirements

| D3 requirement | Where it lives | Status |
| --- | --- | --- |
| Inputs: specialty, EHR, turnaround, batch habits (+ others) | `Provider` in `matching_algorithm.py`; form + backend profile in `live_queue_server.py` | ✅ |
| Suggested assignment table moving toward 3:1 | `run_matching` / `run_commure_dataset.py` (batch-smoothed); live queues in the app | ✅ |
| Priority scoring: turnaround > specialty > EHR > time zone | `match_score_1` — weights **40 / 30 / 20 / 10** | ✅ |
| Pseudocode + actual implementation | `pseudocode-revised.docx` ↔ `matching_algorithm.py` + `live_queue_server.py` | ✅ |

Prototype run (greenfield): 1,602 notes routed, avg Match Score 1 **99.8/100**,
specialty match **99.1%**, EHR match **98.6%**, 0 pool fall-throughs.

## 2. Your interactive requirements

| Requirement | Status | Notes |
| --- | --- | --- |
| Frontend inputs = specialty, EHR, SLA, note, **timestamp** only | ✅ | `live_queue_interface.jsx` form — nothing else is entered |
| Show which MDS the note is queued to | ✅ | per-MDS queue cards + Universal Pool card |
| **All MDS details in the backend** | ✅ | roster read from the MySQL `mds` table |
| **Provider capacity considered — but in the backend** | ✅ (improved) | see the fix below |
| MDS completes a note → queue updates | ✅ | `POST /api/notes/<id>/complete` dequeues + frees capacity |

## 3. Pseudocode correctness for Deliverable 3 — verdict

**The pseudocode is correct and complete for Deliverable 3.** Phase 1 (intake)
attaches the full provider profile including batch habits; Phase 2 applies the
SLA gate then Match Score 1 with the exact required priority order; batch
smoothing spreads bursts to push the ratio toward 3:1. Match Score 2 and the
watchdog (Phase 3) go beyond D3's core but support it.

Two cosmetic notes (not errors): `match_score_1` in the doc references `sla_cap`
without recomputing it locally (it is set in the SLA gate), and the timezone
index list is implied. The code computes both explicitly.

## 4. Flowchart ↔ code alignment

Traced box-by-box; the code matches the flowchart:

- **Phase 1 Intake** — note finalized → provider profile stamped → SLA deadline →
  batch? (batch smoothing / single route). `intake` / `_submit`.
- **Phase 2 Routing** — read live MDS state → SLA gate → any qualified MDS? →
  Match Score 1 picks best (else Universal Pool spike valve) → enqueue by time
  remaining. `_route`.
- **Phase 3 Watchdog** — 5-min urgency + projected finish → urgency ladder →
  T-120 (3-reds) → T-60 (critical/opened) → T-45 (auto-pool) → T-25 (pair
  protocol) → finalize. `_watchdog_note`.
- **Alert levels 1/2/3** — logged on every routing, red-zone, and pool/pair
  event. `_log(level, …)`.

**One diagram note to double-check:** on the **T-60** node ("note not opened?"),
the flowchart routes the *opened* branch into "can you start & finish it by
time?" and the *not-opened* branch into "stays." The Strategy doc (Section E)
and the pseudocode do the reverse — *not opened* → hard push (keep if the MDS
says yes, otherwise rescue via Match Score 2). The code follows the Strategy
doc. If the diagram is meant to match, swap the yes/no labels on that node (or
rephrase it to "note opened?").

## 5. What changed this pass

1. **Provider capacity is now genuinely considered in routing.** Match Score 1
   remains the primary decision, but among equally-best MDS the note is now
   placed on the one that can best absorb that provider's daily volume
   (`avg_notes_per_day`) — lowest projected utilization once the provider's
   stream lands. Capacity stays a backend-held input; the form is untouched.
   (`_route`)

2. **Watchdog bands made exact.** The gates now fire in the precise
   mutually-exclusive bands from the pseudocode/flowchart — T-25 `ml ≤ 25`,
   T-45 `25 < ml ≤ 45`, T-60 `45 < ml ≤ 60`, T-120 `60 < ml ≤ 120` — so a note
   cascades through them exactly as drawn. (`_watchdog_note`)

Verified live against MySQL: 4-field intake with backend-filled capacity;
capacity-aware spreading of identical notes; complete-updates-queue; and each
watchdog gate (T-120 3-reds release, T-60 rescue, T-45 auto-pool, T-25 pair).
