"""
Provider-to-MDS Matching Algorithm
Commure AI Scribe — Match Score 1 & Match Score 2
Based on the Segmentation & Matching Strategy document + Flowchart
 
================================================================================
PSEUDOCODE OVERVIEW
================================================================================
 
PHASE 1: INTAKE
    1. Ambient AI note arrives (webhook event)
    2. Attach provider profile: SLA tier, specialty, EHR, sending pattern, timezone
    3. Stamp SLA deadline based on turnaround_hours (12h / 24h / 48h)
    4. If batch sender:
         → BATCH SMOOTHING: split the burst across multiple qualified MDSs
         → Log as Level 1 AUTO event
    5. Proceed to Routing
 
PHASE 2: ROUTING (MATCH SCORE 1)
    1. Read live MDS state
    2. Apply SLA GATE — remove every MDS that cannot hit the deadline:
         - 12h note → MDS must be under 75% booked after taking this note
         - 24h note → MDS must be under 85% booked
         - 48h note → MDS must be under 95% booked
    3. If no qualified MDS passes the gate:
         → Route to UNIVERSAL POOL (spike valve) + alert
    4. Score every remaining MDS using MATCH SCORE 1:
         Turnaround Safety (weight 40):
             - Ends up under 60% booked     → 40 pts
             - 60% up to the SLA tier cap   → 30 pts
         Specialty (weight 30):
             - Primary match                → 30 pts
             - Certified secondary match    → 18 pts
             - No match                     →  0 pts
         EHR System (weight 20):
             - Primary match                → 20 pts
             - Certified secondary match    → 14 pts
             - No match                     →  0 pts
         Time Zone (weight 10):
             - Same timezone                → 10 pts
             - Adjacent timezone            →  6 pts
             - Other                        →  2 pts
    5. Highest score wins → assign note to that MDS
    6. Enqueue, ordered by time remaining to SLA deadline
 
PHASE 3: 5-MINUTE WATCHDOG
    Every 5 minutes, for every note in every queue:
    1. Update urgency + projected finish time
    2. Apply URGENCY LADDER:
         AMBER  (T-240): under 4h of budget left → move up in queue
         RED    (T-120): last 15% of budget       → goes first, lead alerted
         CRITICAL (T-60): 60 min left, not opened → hard push to MDS
    3. On RED:
         - T-120 Watchdog counts reds per MDS
         - If 3 reds on one MDS:
             → MDS decides: release one red note, or keep all
             → If release: pick rescuer via MATCH SCORE 2
         - If < 3 reds: stays in MDS queue
    4. T-60 Watchdog (CRITICAL, note not opened):
         → Ask MDS: "Can you start & finish it by time?"
         → Yes: stays in MDS queue
         → No:  pick rescuer via MATCH SCORE 2
    5. MATCH SCORE 2 — pick the rescuer:
         Gates (must pass ALL):
             - Rescuer knows the EHR system
             - Holds at least certified secondary specialty (or is pool with QA)
             - Stays inside the note's SLA cap
         Scoring:
             Readiness (weight 40):
                 - Idle or just finished       → 40 pts
                 - About to finish current     → 30 pts
                 - Mid-chart                   →  0 pts
             Queue Health (weight 30):
                 - No amber or red waiting     → 30 pts
                 - Amber only                  → 15 pts
                 - Any red waiting             →  0 pts
             Headroom (weight 20):
                 - Ends up under 60% booked    → 20 pts
                 - 60% up to SLA cap           → 10 pts
             Fit — tiebreaker (weight 10):
                 - Specialty: primary 6, secondary 4
                 - EHR: primary 4, secondary 2.5
         Rescue rule:
             Move ONLY if best rescuer scores >= 60 AND finishes sooner than staying.
             Otherwise note stays, pinned first, re-checked in 5 min.
             Exception: T-45 → straight to universal pool.
    6. If good rescuer available:
         → REASSIGN to rescuer
    7. If no good rescuer:
         → UNIVERSAL POOL, keep re-checking every 5 min
    8. T-45 Watchdog: still not opened by anyone
         → AUTO-MOVE to universal pool (guaranteed start)
    9. T-25 Watchdog: not finalized / not on track
         → PAIR PROTOCOL: helper joins, owner keeps clinical + sign-off,
           helper takes codes + formatting. Ops alerted.
    10. On track → MDS finalizes note
    11. Metrics store → nightly re-score / weekly re-match
 
ALERT LEVELS:
    Level 1 · AUTO:        System acts and logs (batch smoothing, amber, red pinning)
    Level 2 · ON-DUTY LEAD: Slack alert for all red-zone events
    Level 3 · OPS MANAGER:  Paged for T-45 pool moves, T-25 pairs, ratio drift ±0.3
 
================================================================================
"""
 
from dataclasses import dataclass, field
from typing import Optional
from enum import Enum
 
 
# ─── Data Models ──────────────────────────────────────────────────────────────
 
class UrgencyLevel(Enum):
    GREEN = "GREEN"
    AMBER = "AMBER"       # T-240: under 4h left
    RED = "RED"            # T-120: last 15% of budget
    CRITICAL = "CRITICAL"  # T-60:  60 min left, not opened
 
 
class MdsStatus(Enum):
    IDLE = "IDLE"
    JUST_FINISHED = "JUST_FINISHED"    # just wrapped a chart, ready to pick up next
    ABOUT_TO_FINISH = "ABOUT_TO_FINISH"
    MID_CHART = "MID_CHART"
 
 
@dataclass
class Provider:
    provider_id: str
    provider_name: str
    specialty: str
    ehr_system: str
    turnaround_hours: int          # 12, 24, or 48
    batch_sending: bool
    avg_notes_per_day: int
    timezone: str                  # EST, CST, MST, PST
 
 
@dataclass
class MDS:
    mds_id: str
    mds_name: str
    specialty: str
    ehr_system: str
    capacity_notes_per_day: int
    current_notes: int = 0
    secondary_specialty: str = ""
    secondary_ehr: str = ""
    timezone: str = "EST"
    universal_pool: bool = False   # broadly-trained spike-valve MDS; secondary skills = "All"
    # Watchdog fields (used by Match Score 2)
    status: MdsStatus = MdsStatus.IDLE
    red_count: int = 0
    amber_count: int = 0
 
 
@dataclass
class MatchResult:
    provider_id: str
    mds_id: str
    score: int
    turnaround_pts: int
    specialty_pts: int
    ehr_pts: int
    timezone_pts: int
    specialty_match: str           # "Primary" / "Secondary" / "None"
    ehr_match: str                 # "Primary" / "Secondary" / "None"
    util_after: float
    sla_cap: float
    reason: str                    # "Qualified" / "Exceeds SLA cap" / "Universal Pool"
    note_index: int = 1
    total_notes: int = 1
 
 
# ─── Constants ────────────────────────────────────────────────────────────────
 
# SLA gate: max utilization allowed after taking the note
SLA_CAPS = {
    12: 0.75,   # 12h turnaround → MDS must stay under 75%
    24: 0.85,   # 24h → under 85%
    48: 0.95,   # 48h → under 95%
}
 
# Timezone adjacency for scoring
TIMEZONE_ORDER = ["EST", "CST", "MST", "PST"]

# Universal-pool MDSs carry this sentinel as their secondary specialty / EHR,
# meaning "certified-secondary competent across every specialty and EHR"
# (achieved via broad cross-training + QA double-review).
UNIVERSAL_SKILL = "All"
 
 
# ─── MATCH SCORE 1 ───────────────────────────────────────────────────────────
#
# PSEUDOCODE:
#   input:  one provider, one MDS (with current load)
#   output: MatchResult with score or -1 if SLA gate fails
#
#   1. Compute util_after = (current_notes + 1) / capacity
#   2. If util_after > SLA_CAP[turnaround_hours] → REJECT (score = -1)
#   3. Turnaround safety (40 pts):
#        util_after < 0.60         → 40
#        0.60 <= util_after <= cap → 30
#   4. Specialty (30 pts):
#        primary match             → 30
#        secondary match           → 18
#        no match                  →  0
#   5. EHR (20 pts):
#        primary match             → 20
#        secondary match           → 14
#        no match                  →  0
#   6. Timezone (10 pts):
#        same                      → 10
#        adjacent (±1 zone)        →  6
#        other                     →  2
#   7. total = turnaround + specialty + ehr + timezone
#   8. Return MatchResult
#
 
def match_score_1(provider: Provider, mds: MDS) -> MatchResult:
    """Score a single provider-MDS pair. Returns score -1 if SLA gate fails."""
 
    sla_cap = SLA_CAPS.get(provider.turnaround_hours, 0.85)
    util_after = (mds.current_notes + 1) / mds.capacity_notes_per_day
 
    # ── SLA Gate ──────────────────────────────────────────────────────
    if util_after > sla_cap:
        return MatchResult(
            provider_id=provider.provider_id, mds_id=mds.mds_id,
            score=-1, turnaround_pts=0, specialty_pts=0, ehr_pts=0, timezone_pts=0,
            specialty_match="N/A", ehr_match="N/A",
            util_after=util_after, sla_cap=sla_cap,
            reason=f"Exceeds SLA cap ({util_after:.0%} > {sla_cap:.0%})"
        )
 
    # ── Turnaround Safety (40) ────────────────────────────────────────
    if util_after < 0.60:
        turnaround_pts = 40    # real cushion
    else:
        turnaround_pts = 30    # works, but tight
 
    # ── Specialty (30) ────────────────────────────────────────────────
    if mds.specialty == provider.specialty:
        specialty_pts, spec_label = 30, "Primary"
    elif mds.secondary_specialty in (provider.specialty, UNIVERSAL_SKILL):
        specialty_pts, spec_label = 18, "Secondary"
    else:
        specialty_pts, spec_label = 0, "None"
 
    # ── EHR (20) ──────────────────────────────────────────────────────
    if mds.ehr_system == provider.ehr_system:
        ehr_pts, ehr_label = 20, "Primary"
    elif mds.secondary_ehr in (provider.ehr_system, UNIVERSAL_SKILL):
        ehr_pts, ehr_label = 14, "Secondary"
    else:
        ehr_pts, ehr_label = 0, "None"
 
    # ── Timezone (10) ─────────────────────────────────────────────────
    p_idx = TIMEZONE_ORDER.index(provider.timezone) if provider.timezone in TIMEZONE_ORDER else -1
    m_idx = TIMEZONE_ORDER.index(mds.timezone) if mds.timezone in TIMEZONE_ORDER else -1
 
    if p_idx >= 0 and m_idx >= 0:
        diff = abs(p_idx - m_idx)
        if diff == 0:
            tz_pts = 10     # same
        elif diff == 1:
            tz_pts = 6      # adjacent
        else:
            tz_pts = 2      # other
    else:
        tz_pts = 2
 
    total = turnaround_pts + specialty_pts + ehr_pts + tz_pts
 
    return MatchResult(
        provider_id=provider.provider_id, mds_id=mds.mds_id,
        score=total,
        turnaround_pts=turnaround_pts, specialty_pts=specialty_pts,
        ehr_pts=ehr_pts, timezone_pts=tz_pts,
        specialty_match=spec_label, ehr_match=ehr_label,
        util_after=util_after, sla_cap=sla_cap,
        reason="Qualified"
    )
 
 
# ─── MATCH SCORE 2 (Rescue / Reassignment) ───────────────────────────────────
#
# PSEUDOCODE:
#   input:  one provider (whose note needs rescuing), one candidate MDS
#   output: score or -1 if gates fail
#
#   GATES (must pass ALL):
#     1. Candidate knows the EHR (primary or secondary)
#     2. Candidate holds at least certified secondary specialty (or is pool)
#     3. Taking the note keeps candidate under the SLA cap
#
#   SCORING:
#     Readiness (40):
#         IDLE or JUST_FINISHED         → 40
#         ABOUT_TO_FINISH current chart → 30
#         MID_CHART                     →  0
#     Queue Health (30):
#         no amber or red waiting       → 30
#         amber only (no red)           → 15
#         any red waiting               →  0
#     Headroom (20):
#         under 60% booked after taking → 20
#         60% to SLA cap               → 10
#     Fit — tiebreaker (10):
#         specialty: primary 6, secondary 4
#         EHR:       primary 4, secondary 2.5
#
#   RESCUE RULE:
#     Move ONLY if score >= 60 AND rescuer finishes sooner than current MDS.
#     Otherwise: note stays pinned first, re-checked in 5 min.
#     Exception: at T-45 → auto-move to universal pool.
#
 
def match_score_2(provider: Provider, candidate: MDS) -> Optional[int]:
    """Score a rescue candidate. Returns None if gates fail, else integer score."""
 
    sla_cap = SLA_CAPS.get(provider.turnaround_hours, 0.85)
    util_after = (candidate.current_notes + 1) / candidate.capacity_notes_per_day
 
    # ── Gate 1: EHR knowledge ─────────────────────────────────────────
    ehr_ok = (candidate.ehr_system == provider.ehr_system or
              candidate.secondary_ehr in (provider.ehr_system, UNIVERSAL_SKILL))
    if not ehr_ok:
        return None
 
    # ── Gate 2: Specialty competence (certified secondary, or pool via "All") ──
    spec_ok = (candidate.specialty == provider.specialty or
               candidate.secondary_specialty in (provider.specialty, UNIVERSAL_SKILL))
    if not spec_ok:
        return None
 
    # ── Gate 3: SLA cap ───────────────────────────────────────────────
    if util_after > sla_cap:
        return None
 
    # ── Readiness (40) ────────────────────────────────────────────────
    if candidate.status in (MdsStatus.IDLE, MdsStatus.JUST_FINISHED):
        readiness = 40
    elif candidate.status == MdsStatus.ABOUT_TO_FINISH:
        readiness = 30
    else:
        readiness = 0
 
    # ── Queue Health (30) ─────────────────────────────────────────────
    if candidate.red_count == 0 and candidate.amber_count == 0:
        queue_health = 30
    elif candidate.red_count == 0:
        queue_health = 15
    else:
        queue_health = 0
 
    # ── Headroom (20) ─────────────────────────────────────────────────
    if util_after < 0.60:
        headroom = 20
    else:
        headroom = 10
 
    # ── Fit — tiebreaker (10) ─────────────────────────────────────────
    fit = 0.0
    # Specialty component (max 6)
    if candidate.specialty == provider.specialty:
        fit += 6
    elif candidate.secondary_specialty in (provider.specialty, UNIVERSAL_SKILL):
        fit += 4
    # EHR component (max 4)
    if candidate.ehr_system == provider.ehr_system:
        fit += 4
    elif candidate.secondary_ehr in (provider.ehr_system, UNIVERSAL_SKILL):
        fit += 2.5
 
    return int(readiness + queue_health + headroom + fit)
 
 
# ─── BATCH SMOOTHING ─────────────────────────────────────────────────────────
#
# PSEUDOCODE:
#   For batch senders, every burst is split across several qualified MDSs.
#   This prevents a single MDS from being flooded and ensures familiarity
#   grows across the team (no single-point dependency).
#
#   1. Sort providers by tightest SLA first (12h before 24h before 48h)
#   2. For each provider:
#        if batch_sending:
#            notes_to_assign = min(avg_notes_per_day, 5)  # cap per cycle
#        else:
#            notes_to_assign = 1
#   3. For each note:
#        a. Score all MDSs via match_score_1
#        b. For batch: penalize any MDS already assigned in this burst
#           (subtract 15 pts per prior assignment to force spreading)
#        c. Pick highest adjusted score
#        d. If no MDS qualifies → route to Universal Pool
#        e. Increment that MDS's load for subsequent scoring
#
 
def run_matching(providers: list[Provider], mds_list: list[MDS]) -> list[MatchResult]:
    """
    Full matching engine: SLA gate → Match Score 1 → batch smoothing.
    Returns a list of MatchResult for every note of every provider.
    """
 
    results: list[MatchResult] = []
 
    # Sort providers: tightest SLA first (12h → 24h → 48h)
    sorted_providers = sorted(providers, key=lambda p: p.turnaround_hours)
 
    # Track running MDS load (starts from current_notes)
    mds_load: dict[str, int] = {m.mds_id: m.current_notes for m in mds_list}

    # Universal-pool MDSs are the trigger-only spike valve: held OUT of normal
    # Match Score 1 routing so they stay free (<50% target), used only on
    # fall-through when no regular MDS can take the note.
    regular_mds = [m for m in mds_list if not m.universal_pool]
    pool_mds    = [m for m in mds_list if m.universal_pool]
 
    for prov in sorted_providers:
 
        # Batch senders get spread; single senders get 1 assignment
        notes_count = min(prov.avg_notes_per_day, 5) if prov.batch_sending else 1
 
        assigned_this_burst: list[str] = []   # track MDS IDs assigned in this burst
 
        for n in range(notes_count):
 
            best_mds: Optional[MDS] = None
            best_result: Optional[MatchResult] = None
            best_adjusted: int = -1
 
            for mds in regular_mds:
 
                # Create a virtual MDS snapshot with current running load
                virtual_mds = MDS(
                    mds_id=mds.mds_id, mds_name=mds.mds_name,
                    specialty=mds.specialty, secondary_specialty=mds.secondary_specialty,
                    ehr_system=mds.ehr_system, secondary_ehr=mds.secondary_ehr,
                    capacity_notes_per_day=mds.capacity_notes_per_day,
                    current_notes=mds_load[mds.mds_id],
                    timezone=mds.timezone,
                    universal_pool=mds.universal_pool,
                )
 
                result = match_score_1(prov, virtual_mds)
 
                if result.score < 0:
                    continue   # SLA gate failed
 
                # Batch smoothing: penalize MDS already used in this burst
                adjusted_score = result.score
                prior_count = assigned_this_burst.count(mds.mds_id)
                if prov.batch_sending and prior_count > 0:
                    adjusted_score -= prior_count * 15
 
                if adjusted_score > best_adjusted:
                    best_mds = mds
                    best_result = result
                    best_adjusted = adjusted_score
 
            if best_mds and best_result:
                # Assign this note
                mds_load[best_mds.mds_id] += 1
                assigned_this_burst.append(best_mds.mds_id)
 
                best_result.note_index = n + 1
                best_result.total_notes = notes_count
                results.append(best_result)
            elif pool_mds:
                # No regular MDS qualified → hand to the least-loaded pool member.
                # The pool guarantees an instant start, so it takes the note even
                # if that pushes it past the SLA cap (flagged in the reason).
                pool_pick = min(pool_mds,
                                key=lambda m: mds_load[m.mds_id] / m.capacity_notes_per_day)
                virtual_pool = MDS(
                    mds_id=pool_pick.mds_id, mds_name=pool_pick.mds_name,
                    specialty=pool_pick.specialty, secondary_specialty=pool_pick.secondary_specialty,
                    ehr_system=pool_pick.ehr_system, secondary_ehr=pool_pick.secondary_ehr,
                    capacity_notes_per_day=pool_pick.capacity_notes_per_day,
                    current_notes=mds_load[pool_pick.mds_id],
                    timezone=pool_pick.timezone, universal_pool=True,
                )
                pr = match_score_1(prov, virtual_pool)
                if pr.score < 0:
                    # Pool is over cap but still guarantees a start: keep the note,
                    # report points for its "All" secondary competence.
                    util_after = (mds_load[pool_pick.mds_id] + 1) / pool_pick.capacity_notes_per_day
                    pr = MatchResult(
                        provider_id=prov.provider_id, mds_id=pool_pick.mds_id,
                        score=0, turnaround_pts=0, specialty_pts=18, ehr_pts=14, timezone_pts=0,
                        specialty_match="Secondary", ehr_match="Secondary",
                        util_after=util_after, sla_cap=SLA_CAPS.get(prov.turnaround_hours, 0.85),
                        reason="Universal Pool (fall-through, over cap)",
                    )
                else:
                    pr.reason = "Universal Pool (fall-through)"
                mds_load[pool_pick.mds_id] += 1
                assigned_this_burst.append(pool_pick.mds_id)
                pr.note_index = n + 1
                pr.total_notes = notes_count
                results.append(pr)
            else:
                # No regular MDS and no pool defined → sentinel spike valve.
                results.append(MatchResult(
                    provider_id=prov.provider_id, mds_id="UNIVERSAL_POOL",
                    score=0, turnaround_pts=0, specialty_pts=0, ehr_pts=0, timezone_pts=0,
                    specialty_match="N/A", ehr_match="N/A",
                    util_after=0, sla_cap=SLA_CAPS.get(prov.turnaround_hours, 0.85),
                    reason="No qualified MDS — routed to Universal Pool",
                    note_index=n + 1, total_notes=notes_count,
                ))
 
    return results
 
 
# ─── WATCHDOG RESCUE FLOW ────────────────────────────────────────────────────
#
# PSEUDOCODE:
#   input:  provider whose note is at risk, list of all MDSs, minutes_remaining
#   output: rescuer MDS ID or "UNIVERSAL_POOL"
#
#   1. Determine urgency:
#        minutes_remaining <= 60  → CRITICAL (T-60)
#        minutes_remaining <= 120 → RED      (T-120)
#        minutes_remaining <= 240 → AMBER    (T-240)
#   2. If T-45 (minutes_remaining <= 45):
#        → auto-move to universal pool, no scoring
#   3. Score all candidate MDSs via match_score_2
#   4. Filter: only candidates scoring >= 60
#   5. Pick highest scorer
#   6. Apply rescue rule:
#        Move only if rescuer finishes sooner than current MDS
#        Otherwise: note stays, pinned first, re-check in 5 min
#   7. If no rescuer qualifies → universal pool (re-check 5 min)
#
def estimate_projected_finish(mds: MDS) -> float:
    """
    Estimate of how soon this MDS would realistically finish a note if it took
    it now (lower = sooner). Concrete stand-in for the pseudocode's abstract
    `projected_finish`, driven by how busy the MDS is right now:
      - readiness state  (idle/just-finished start immediately; mid-chart waits)
      - notes already queued ahead of it (reds first, then ambers)
      - current utilization
    """
    state_delay = {
        MdsStatus.IDLE: 0.0,
        MdsStatus.JUST_FINISHED: 0.0,
        MdsStatus.ABOUT_TO_FINISH: 10.0,
        MdsStatus.MID_CHART: 25.0,
    }.get(mds.status, 25.0)
    queue_delay = mds.red_count * 15.0 + mds.amber_count * 7.0
    load_delay = (mds.current_notes / mds.capacity_notes_per_day) * 30.0 \
        if mds.capacity_notes_per_day else 0.0
    return state_delay + queue_delay + load_delay


def find_rescuer(
    provider: Provider,
    mds_list: list[MDS],
    minutes_remaining: int,
    current_mds_id: str,
) -> str:
    """
    Watchdog rescue flow. Returns rescuer MDS ID or 'UNIVERSAL_POOL'.
    """
 
    # T-45: auto-move to universal pool
    if minutes_remaining <= 45:
        return "UNIVERSAL_POOL"
 
    # Locate the current (overwhelmed) MDS so we can compare finish times
    current_mds = next((m for m in mds_list if m.mds_id == current_mds_id), None)
 
    # Score all candidates (excluding the current overwhelmed MDS)
    candidates: list[tuple[MDS, int]] = []
 
    for mds in mds_list:
        if mds.mds_id == current_mds_id:
            continue
 
        score = match_score_2(provider, mds)
        if score is not None and score >= 60:
            candidates.append((mds, score))
 
    if not candidates:
        return "UNIVERSAL_POOL"
 
    # Pick highest scorer
    candidates.sort(key=lambda x: x[1], reverse=True)
    best_mds, _best_score = candidates[0]
 
    # Rescue rule: reassign ONLY if the rescuer would finish SOONER than staying
    # put. A rescue must never silently create a new breach — if the best
    # candidate is not faster than the current MDS, keep the note (pinned first)
    # in the pool and re-check on the next 5-min cycle.
    if current_mds is not None and \
       estimate_projected_finish(best_mds) >= estimate_projected_finish(current_mds):
        return "UNIVERSAL_POOL"
 
    return best_mds.mds_id
 
 
# ─── DEMO / TEST ──────────────────────────────────────────────────────────────
 
if __name__ == "__main__":
 
    # ── Test Data ─────────────────────────────────────────────────────
    providers = [
        Provider("P001", "Dr. Adams",  "Cardiology",      "Epic",   12, True,  15, "EST"),
        Provider("P002", "Dr. Brown",  "Neurology",       "Cerner", 24, False,  8, "CST"),
        Provider("P003", "Dr. Carter", "Orthopedics",     "Epic",   48, True,  12, "EST"),
        Provider("P004", "Dr. Diaz",   "Pediatrics",      "Athena", 12, False, 10, "PST"),
        Provider("P005", "Dr. Evans",  "Cardiology",      "Epic",   24, True,  20, "EST"),
        Provider("P006", "Dr. Fisher", "Family Medicine",  "Cerner", 48, False,  7, "CST"),
    ]
 
    mds_list = [
        MDS("M001", "Alex",  "Cardiology",      "Epic",   40, 10, "Internal Medicine", "Cerner", "EST"),
        MDS("M002", "Bailey","Neurology",       "Cerner", 25,  5, "",                  "Epic",   "CST"),
        MDS("M003", "Casey", "Orthopedics",     "Epic",   30,  8, "",                  "",       "EST"),
        MDS("M004", "Drew",  "Pediatrics",      "Athena", 20,  2, "Family Medicine",   "",       "PST"),
        MDS("M005", "Emery", "Family Medicine",  "Cerner", 35,  4, "",                  "Epic",   "CST"),
        # Universal-pool member: broadly trained (secondary = "All"), reserved out of
        # normal routing, only used on fall-through.
        MDS("M006", "Finley","Primary Care",     "Epic",   30,  0, "All",               "All",    "EST",
            universal_pool=True),
    ]
 
    # ── Run Match Score 1 ─────────────────────────────────────────────
    print("=" * 90)
    print("MATCH SCORE 1 RESULTS")
    print("=" * 90)
 
    results = run_matching(providers, mds_list)
 
    header = f"{'Provider':<14} {'MDS':<18} {'Score':>5}  {'Turn':>4} {'Spec':>4} {'EHR':>4} {'TZ':>3}  {'Spec Match':<10} {'EHR Match':<10} {'Util%':>6}  {'Note':>5}  {'Status'}"
    print(header)
    print("-" * len(header))
 
    for r in results:
        print(
            f"{r.provider_id:<14} "
            f"{r.mds_id:<18} "
            f"{r.score:>5}  "
            f"{r.turnaround_pts:>4} "
            f"{r.specialty_pts:>4} "
            f"{r.ehr_pts:>4} "
            f"{r.timezone_pts:>3}  "
            f"{r.specialty_match:<10} "
            f"{r.ehr_match:<10} "
            f"{r.util_after:>5.1%}  "
            f"{r.note_index}/{r.total_notes:>3}  "
            f"{r.reason}"
        )
 
    # ── Run Match Score 2 (Rescue demo) ───────────────────────────────
    print()
    print("=" * 90)
    print("MATCH SCORE 2 — RESCUE DEMO")
    print(f"Scenario: Dr. Adams' note stuck on M001 with 90 min remaining")
    print("=" * 90)
 
    # Simulate M001 overloaded for rescue
    mds_list[0].status = MdsStatus.MID_CHART
    mds_list[0].red_count = 2
 
    rescuer = find_rescuer(providers[0], mds_list, minutes_remaining=90, current_mds_id="M001")
    print(f"Rescuer selected: {rescuer}")
 
    if rescuer != "UNIVERSAL_POOL":
        for m in mds_list:
            if m.mds_id == rescuer:
                score = match_score_2(providers[0], m)
                print(f"  Rescue score: {score}/100")
                break
 
    # T-45 auto-pool demo
    print()
    rescuer_45 = find_rescuer(providers[0], mds_list, minutes_remaining=40, current_mds_id="M001")
    print(f"T-45 override (40 min left): {rescuer_45}")
 

