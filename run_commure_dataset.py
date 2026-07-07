"""
Run the matching engine on the Commure-scale dataset (600 providers / 500 MDS /
assignments). Bridges the dataset schema to the engine:

  * MDS `current_notes`  <- SUM(avg_daily_notes_assigned) from assignments.csv
  * providers `timezone` <- defaulted to EST (the source data has no timezone,
                            so the 10-pt zone factor becomes a neutral tiebreaker)
  * secondary_specialty / secondary_ehr / status <- dataclass defaults

Prints (1) the CURRENT static state from the assignments (the "before") — only
when assignments.csv is present — then (2) a greenfield re-match by the engine
(the "after"). With no preassigned table, only providers.csv and mds.csv are
required; the "before" section is skipped.

    python3 run_commure_dataset.py                 # console summary only
    python3 run_commure_dataset.py --out results.xlsx   # also write the spreadsheet
"""
import os, sys, time, pandas as pd
from matching_algorithm import Provider, MDS, run_matching

def _locate(name, *upload_names):
    """Return a path to the source table (next to this script or in uploads), else None."""
    if os.path.exists(name):
        return name
    for up_name in upload_names:
        up = os.path.join("/mnt/user-data/uploads", up_name)
        if os.path.exists(up):
            return up
    return None

def _find(name, *upload_names):
    """Required source table — exit if it cannot be found."""
    path = _locate(name, *upload_names)
    if path is None:
        sys.exit(f"Could not find {name} (put providers.csv and mds.csv next to this script).")
    return path

prov_df = pd.read_csv(_find("providers.csv",   "1783308979419_providers.csv"))
mds_df  = pd.read_csv(_find("mds.csv",         "mds_updated.csv",
                            "1783317846013_mds.csv", "1783308979419_mds.csv"))
# assignments.csv is OPTIONAL: only used to show the "before" state and for a
# live-load run. With no preassigned table the matcher assigns from scratch.
_asg_path = _locate("assignments.csv", "1783308979419_assignments.csv")
asg_df    = pd.read_csv(_asg_path) if _asg_path else None

# ── Normalize MDS schema ──────────────────────────────────────────────────────
# Supports both the old single-skill file (specialty / ehr_system) and the new
# primary+secondary file (primary_specialty / secondary_specialty / primary_ehr /
# secondary_ehr / universal_pool). Downstream code uses `specialty`/`ehr_system`
# as the PRIMARY skill, plus the secondary + universal_pool columns.
if "primary_specialty" in mds_df.columns:
    mds_df = mds_df.rename(columns={"primary_specialty": "specialty",
                                    "primary_ehr": "ehr_system"})
for c, default in (("secondary_specialty", ""), ("secondary_ehr", ""),
                   ("universal_pool", "No")):
    if c not in mds_df.columns:
        mds_df[c] = default
mds_df["secondary_specialty"] = mds_df["secondary_specialty"].fillna("")
mds_df["secondary_ehr"]       = mds_df["secondary_ehr"].fillna("")
mds_df["universal_pool"]      = mds_df["universal_pool"].fillna("No")

# derive current load per MDS from the assignment table (empty when absent)
load = (asg_df.groupby("mds_id")["avg_daily_notes_assigned"].sum().to_dict()
        if asg_df is not None else {})
mds_spec = mds_df.set_index("mds_id")["specialty"].to_dict()
mds_ehr  = mds_df.set_index("mds_id")["ehr_system"].to_dict()
cap      = mds_df.set_index("mds_id")["capacity_notes_per_day"].to_dict()

def build_providers():
    return [Provider(r.provider_id, r.provider_name, r.specialty, r.ehr_system,
                     int(r.turnaround_hours),
                     str(r.batch_sending).lower() == "batch",
                     int(r.avg_notes_per_day), "EST")
            for r in prov_df.itertuples()]

def _is_universal(v) -> bool:
    return str(v).strip().lower() in ("yes", "true", "1")

def build_mds(current_from_assignments: bool):
    out = []
    for r in mds_df.itertuples():
        cur = int(load.get(r.mds_id, 0)) if current_from_assignments else 0
        out.append(MDS(r.mds_id, r.mds_name, r.specialty, r.ehr_system,
                       int(r.capacity_notes_per_day), current_notes=cur,
                       secondary_specialty=str(getattr(r, "secondary_specialty", "") or ""),
                       secondary_ehr=str(getattr(r, "secondary_ehr", "") or ""),
                       universal_pool=_is_universal(getattr(r, "universal_pool", "No")),
                       timezone="EST"))
    return out

def write_results_xlsx(results, prov_by_id, mds_list, out_path):
    """Write the two-sheet formatted match_results workbook (needs openpyxl)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    lbl = lambda s: "No match" if s in ("None", "N/A") else s
    name_by_id = {x.mds_id: x.mds_name for x in mds_list}
    ARIAL = "Arial"
    hf = PatternFill("solid", fgColor="1F3864"); hfont = Font(name=ARIAL, bold=True, color="FFFFFF", size=10)
    secf = PatternFill("solid", fgColor="FFF2CC"); poolf = PatternFill("solid", fgColor="E2EFDA")
    thin = Side(style="thin", color="D9D9D9"); bd = Border(left=thin, right=thin, top=thin, bottom=thin)

    wb = Workbook(); ws = wb.active; ws.title = "Match Results"
    cols = ["Source", "Provider_ID", "Provider_Name", "Specialty", "EHR", "SLA_Hours", "Batch", "Note",
            "MDS_ID", "MDS_Name", "Score", "Turnaround_Pts", "Specialty_Pts", "EHR_Pts", "TZ_Pts",
            "Spec_Match", "EHR_Match", "Util_After", "Status"]
    ws.append(cols)
    for r in results:
        p = prov_by_id[r.provider_id]
        ws.append(["Engine (greenfield)", r.provider_id, p.provider_name, p.specialty, p.ehr_system,
                   p.turnaround_hours, "Yes" if p.batch_sending else "No", f"{r.note_index}/{r.total_notes}",
                   r.mds_id, name_by_id.get(r.mds_id, "POOL"), r.score, r.turnaround_pts, r.specialty_pts,
                   r.ehr_pts, r.timezone_pts, lbl(r.specialty_match), lbl(r.ehr_match),
                   round(r.util_after, 4), r.reason])
    for c in range(1, len(cols) + 1):
        cell = ws.cell(1, c); cell.fill = hf; cell.font = hfont
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row):
        for cell in row:
            cell.font = Font(name=ARIAL, size=10); cell.border = bd
        if row[15].value == "Secondary" or row[16].value == "Secondary":
            for cell in row: cell.fill = secf
        ws.cell(row[0].row, 18).number_format = "0.0%"
    ws.freeze_panes = "A2"
    for i, w in enumerate([20, 11, 16, 17, 10, 9, 7, 7, 9, 11, 7, 8, 9, 8, 7, 11, 11, 9, 30], 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    ws2 = wb.create_sheet("MDS Load")
    new_assigned = {}
    for r in results:
        if r.mds_id in name_by_id:
            new_assigned[r.mds_id] = new_assigned.get(r.mds_id, 0) + 1
    ws2.append(["MDS_ID", "MDS_Name", "Universal_Pool", "Capacity", "Existing", "New_Assigned", "Total", "Utilization"])
    for x in mds_list:
        ex = x.current_notes; na = new_assigned.get(x.mds_id, 0); tot = ex + na
        util = round(tot / x.capacity_notes_per_day, 4) if x.capacity_notes_per_day else 0
        ws2.append([x.mds_id, x.mds_name, "Yes" if x.universal_pool else "No",
                    x.capacity_notes_per_day, ex, na, tot, util])
    for c in range(1, 9):
        cell = ws2.cell(1, c); cell.fill = hf; cell.font = hfont; cell.alignment = Alignment(horizontal="center")
    for row in ws2.iter_rows(min_row=2, max_row=ws2.max_row):
        for cell in row:
            cell.font = Font(name=ARIAL, size=10); cell.border = bd
        row[7].number_format = "0.0%"
        if row[2].value == "Yes":
            for cell in row: cell.fill = poolf
    ws2.freeze_panes = "A2"
    for i, w in enumerate([9, 12, 15, 10, 10, 13, 8, 12], 1):
        ws2.column_dimensions[get_column_letter(i)].width = w
    wb.save(out_path)


# ── (1) CURRENT STATIC STATE (from assignments, if provided) ──────────────────
before_spec = before_ehr = None
if asg_df is not None:
    print("=" * 78)
    print("BEFORE — current static assignment state (straight from assignments.csv)")
    print("=" * 78)
    util = {m: load[m] / cap[m] * 100 for m in load}
    active = len(load)
    merged = (asg_df.merge(prov_df[["provider_id", "specialty", "ehr_system"]], on="provider_id")
                    .merge(mds_df[["mds_id", "specialty", "ehr_system"]], on="mds_id",
                           suffixes=("_p", "_m")))
    before_spec = (merged.specialty_p == merged.specialty_m).mean() * 100
    before_ehr  = (merged.ehr_system_p == merged.ehr_system_m).mean() * 100
    print(f"  providers                    : {len(prov_df)}")
    print(f"  MDS total / active / idle    : {len(mds_df)} / {active} / {len(mds_df)-active}")
    print(f"  effective ratio              : {len(prov_df)/active:.2f} : 1")
    print(f"  overloaded (>85% util)       : {sum(u>85 for u in util.values())}")
    print(f"  active-but-idle (<40% util)  : {sum(u<40 for u in util.values())}")
    print(f"  specialty match rate         : {before_spec:4.1f}%")
    print(f"  EHR match rate               : {before_ehr:4.1f}%")
else:
    print("=" * 78)
    print("BEFORE — skipped: no assignments table (greenfield / no preassignment)")
    print("=" * 78)

# ── (2) GREENFIELD RE-MATCH by the engine ─────────────────────────────────────
print("\n" + "=" * 78)
print("AFTER — engine re-match from scratch (Match Score 1 + batch smoothing)")
print("=" * 78)
providers = build_providers()
mds_list  = build_mds(current_from_assignments=False)   # start every MDS at 0
t0 = time.time()
results = run_matching(providers, mds_list)
dt = time.time() - t0

def _is_pool(r) -> bool:
    return r.mds_id == "UNIVERSAL_POOL" or str(r.reason).startswith("Universal Pool")

pooled   = [r for r in results if _is_pool(r)]
matched  = [r for r in results if not _is_pool(r)]
spec_hit = sum(1 for r in matched if prov_df.set_index('provider_id').loc[r.provider_id,'specialty'] == mds_spec.get(r.mds_id)) / max(len(matched),1) * 100
ehr_hit  = sum(1 for r in matched if prov_df.set_index('provider_id').loc[r.provider_id,'ehr_system'] == mds_ehr.get(r.mds_id)) / max(len(matched),1) * 100
avg      = sum(r.score for r in matched) / max(len(matched),1)
used_mds = len({r.mds_id for r in matched})
print(f"  notes routed                 : {len(results)}   ({dt:.1f}s)")
print(f"  matched to an MDS / to pool  : {len(matched)} / {len(pooled)}")
print(f"  distinct MDS used            : {used_mds} / {len(mds_df)}")
print(f"  avg Match Score 1            : {avg:.1f} / 100")
_sw = f"   (was {before_spec:.1f}%)" if before_spec is not None else ""
_ew = f"   (was {before_ehr:.1f}%)"  if before_ehr  is not None else ""
print(f"  specialty match rate         : {spec_hit:4.1f}%{_sw}")
print(f"  EHR match rate               : {ehr_hit:4.1f}%{_ew}")
print("\nNote: the engine assigns one watchdog *cycle* (<=5 notes/provider), not full")
print("daily volume, so 'notes routed' is a per-cycle sample, not 600 daily totals.")

# ── (3) OPTIONAL: write the formatted spreadsheet with --out [path] ────────────
def _out_path(argv):
    for i, a in enumerate(argv):
        if a == "--out":
            return argv[i + 1] if i + 1 < len(argv) and not argv[i + 1].startswith("-") else "match_results.xlsx"
        if a.startswith("--out="):
            return a.split("=", 1)[1] or "match_results.xlsx"
    return None

_out = _out_path(sys.argv)
if _out:
    try:
        write_results_xlsx(results, {p.provider_id: p for p in providers}, mds_list, _out)
        print(f"\nWrote spreadsheet -> {_out}   ({len(results)} rows, sheets: Match Results + MDS Load)")
    except ModuleNotFoundError:
        print("\n[--out] openpyxl is required to write .xlsx. Install it with:  pip install openpyxl")