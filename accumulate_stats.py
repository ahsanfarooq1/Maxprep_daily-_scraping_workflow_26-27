"""Stage 4 for the 2026-27 workflow: box scores (+ stats tab) -> accumulated season stats.

Mirrors the old APP/pipeline.py stage 4:
  4a per-game accumulator over the box-score file   (Accumulation_data.process_stats)
  4b stats-tab merge: STATS TAB WINS for any team that has it (merge_all_stats_tab.merge, incl.
     its GP=0 guard); teams that have a stats tab but no box score are added too
  4c TotalGamesChecked repair                        (fix_total_games_checked.py)
Legacy modules are used read-only. In "Scraped data 2026-27/<State>/" it reads
    {st}_box_scores_{sport}_2026_2027.json  and  {st}_all_stats_tab_{sport}_2026_2027.json
and writes
    {st}_accumulated_stats_{sport}_2026_2027.json   (per-game accumulator output)
    Final_{st}_accumulated_{sport}_26_27.json        (the file to share)

    python accumulate_stats.py                       # all states, both sports
    python accumulate_stats.py --state TX,OK --sport boys
    python accumulate_stats.py --no-stats-tab        # box scores only
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor

import wf_core
from stats_tab import final_path_for

os.environ.setdefault("PYTHONIOENCODING", "utf-8")   # legacy modules print arrows; Windows cp1252 would crash
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "Scraped data 2026-27")
CORE = wf_core.CORE_DIR


def add_total_games_scheduled(final, gaps):
    """Add `total_games_scheduled` to every team_total record: the number of games the gap finder
    found on that team's schedule (rows still on the schedule, stale duplicate contests excluded).
    Teams with no schedule rows (e.g. schedule fetch failed) get 0.
    Also adds `wins`, `losses`, `win_pct` (wins / (wins + losses), 3 decimals; null before the first result) from the
    result MaxPreps shows on the team's schedule ("W 88-64"). That result exists even when the box score does not,
    so these are not limited to games with stats. Ties (rare) count in neither wins nor losses."""
    n, wl = {}, {}
    if os.path.exists(gaps):
        with open(gaps, encoding="utf-8") as f:
            for r in json.load(f).get("games", []):
                if r.get("on_schedule", True) and not r.get("duplicate_of"):
                    n[r["team_id"]] = n.get(r["team_id"], 0) + 1
                    if r.get("result") in ("W", "L"):
                        w = wl.setdefault(r["team_id"], [0, 0])
                        w[0 if r["result"] == "W" else 1] += 1
    with open(final, encoding="utf-8") as f:
        recs = json.load(f)
    for i, r in enumerate(recs):
        if r.get("record_type") == "team_total":
            val = n.get(r.get("team_id"), 0)
            w, l = wl.get(r.get("team_id"), (0, 0))
            wlf = {"wins": w, "losses": l, "win_pct": round(w / (w + l), 3) if w + l else None}
            out = {}
            for k, v in r.items():             # key order: GP, TotalGamesChecked, total_games_scheduled, wins, losses, win_pct, ...
                if k not in ("total_games_scheduled", "wins", "losses", "win_pct"):
                    out[k] = v
                if k == "TotalGamesChecked":
                    out["total_games_scheduled"] = val
                    out.update(wlf)
            out.setdefault("total_games_scheduled", val)
            for k2, v2 in wlf.items():
                out.setdefault(k2, v2)
            recs[i] = out
    tmp = final + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(recs, f, indent=4, ensure_ascii=False)       # readable on purpose: humans verify these files
    os.replace(tmp, final)
    return sum(1 for r in recs if r.get("record_type") == "team_total" and r["total_games_scheduled"])


def _align_names(acc, stab):
    """The merge joins on (team_id, team_name). The accumulator writes the master-list name, the
    stats tab a URL-derived one, so a team can differ by name only (e.g. an apostrophe) and would be
    kept twice. Give each stats-tab record the accumulator's name for the same team_id.
    Returns the path to merge with (a temp copy if anything changed, else `stab`)."""
    with open(acc, encoding="utf-8") as f:
        names = {r["team_id"]: r["team_name"] for r in json.load(f) if r.get("record_type") == "team_total"}
    with open(stab, encoding="utf-8") as f:
        recs = json.load(f)
    changed = 0
    for r in recs:
        want = names.get(r.get("team_id"))
        if want and want != r.get("team_name"):
            r["team_name"] = want
            changed += 1
    if not changed:
        return stab
    out = stab + ".aligned.tmp"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(recs, f, ensure_ascii=False)
    print(f"  [stats tab] aligned {changed} record names to the accumulator's team names")
    return out


def accumulate_state(folder, st, sport, season="2026-2027", use_stats_tab=True):
    """Returns a one-line result message."""
    st = st.lower()
    fn = wf_core.season_filename(season)
    box = os.path.join(folder, f"{st}_box_scores_{sport}_{fn}.json")
    stab = os.path.join(folder, f"{st}_all_stats_tab_{sport}_{fn}.json")
    acc = os.path.join(folder, f"{st}_accumulated_stats_{sport}_{fn}.json")
    final = final_path_for(folder, st, sport, season)
    have_box = os.path.exists(box)
    have_stab = use_stats_tab and os.path.exists(stab) and os.path.getsize(stab) > 2
    if not have_box and not have_stab:
        return "skip (no box-score or stats-tab data yet)"
    if CORE not in sys.path:
        sys.path.insert(0, CORE)
    if have_box:
        from Accumulation_data import process_stats
        process_stats(input_file=box, output_file=acc)
    else:
        with open(acc, "w", encoding="utf-8") as f:
            json.dump([], f)
    if have_stab:
        from merge_all_stats_tab import merge
        stab_in = _align_names(acc, stab)
        try:
            res = merge(acc, stab_in, final)
        finally:
            if stab_in != stab and os.path.exists(stab_in):
                os.remove(stab_in)
        if not res:
            return "stats-tab merge FAILED"
        src = f"stats tab wins for {res['replaced']} matched + {res['unmatched']} stats-tab-only teams"
    else:
        shutil.copyfile(acc, final)
        src = "box scores only"
    if have_box:
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
        r = subprocess.run([sys.executable, "-X", "utf8", os.path.join(CORE, "fix_total_games_checked.py"),
                            "--input", final, "--box-scores", box, "--output", final],
                           capture_output=True, text=True, env=env, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            return "TGC fix FAILED: " + (r.stderr or r.stdout)[-300:]
    gaps = os.path.join(folder, f"{st}_data_gaps_{sport}_{fn}.json")
    with_sched = add_total_games_scheduled(final, gaps)
    try:                                                 # "level" (2A, 4A, AAA ...) on every record; see team_levels.py
        import team_levels
        _n, with_level = team_levels.apply_levels(final, folder, st, sport, season)
        lv = f"; level on {with_level}/{_n} records"
    except Exception as e:                               # never lose the data because of the level step
        lv = f"; LEVEL STEP FAILED ({e})"
    try:                                                 # power_score / power_rank from the schedule results; see power_rank.py
        import power_rank
        _pn, pr = power_rank.apply_power(final, gaps, folder, st, sport, season)
        lv += f"; power rank on {pr}/{_pn} teams"
    except Exception as e:
        lv += f"; POWER RANK STEP FAILED ({e})"
    try:                                                 # team_name = the master/team-list name (they must be identical)
        _nm = master_names(final, st, sport, season)
        if _nm:
            lv += f"; team_name aligned to the master list on {_nm} teams"
    except Exception as e:
        lv += f"; NAME ALIGN FAILED ({e})"
    try:                                                 # every game of the team (opponent, result, score); see matchups.py
        import matchups
        _tn, _tg, _gn = matchups.apply_matchups(final, gaps)
        lv += f"; matchups on {_tg}/{_tn} teams ({_gn} games)"
    except Exception as e:
        lv += f"; MATCHUPS STEP FAILED ({e})"
    try:                                                 # MaxPreps' own rank / rating / strength (mp_*); see mp_rankings.py
        import mp_rankings
        _mn, mp = mp_rankings.apply_rankings(final, folder, st, sport, season)
        lv += f"; MaxPreps rank on {mp}/{_mn} records"
    except Exception as e:
        lv += f"; MP RANKINGS STEP FAILED ({e})"
    return f"ok -> {os.path.basename(final)}  ({src}; total_games_scheduled on {with_sched} teams{lv})"


def master_names(final_path, st, sport, season="2026-2027"):
    """Set team_name of every record to the name in the master team list (core/{sport}_basketball_all_states_YY-YY.json),
    which is also the name in Team_list_26-27. MaxPreps' own pages sometimes spell it differently ("A&M Consolidated
    Tigers" vs "Aandm Consolidated Tigers"), and the two must be identical or the team cannot be found by name.
    Matched by team_id (state/city/slug). Teams not in the master keep their name. Returns the number of teams changed."""
    fn = f"{sport}_basketball_all_states_{season[2:4]}-{season[7:9]}.json"
    mp = next((p for p in (os.path.join(HERE, "Input Master File", fn), os.path.join(CORE, fn)) if os.path.exists(p)), None)
    if mp is None:
        return 0
    with open(mp, encoding="utf-8") as f:
        master = json.load(f)
    names = {}
    for state in master.get("byState", {}).values():
        for reg in state.get("regions", {}).values():
            for t in reg.get("teams", []):
                k = "/".join(t["teamUrl"].split("maxpreps.com/")[-1].strip("/").split("/")[:3]).lower()
                if k.split("/")[0] == st.lower() and t.get("teamName"):
                    names[k] = t["teamName"]
    with open(final_path, encoding="utf-8") as f:
        recs = json.load(f)
    changed = set()
    for r in recs:
        k = "/".join((r.get("team_id") or "").split("/")[:3]).lower()
        nm = names.get(k)
        if nm and r.get("team_name") != nm:
            r["team_name"] = nm
            changed.add(k)
    if changed:
        tmp = final_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(recs, f, indent=4, ensure_ascii=False)
        os.replace(tmp, final_path)
    return len(changed)


def _job(j):
    folder, st, sport, season, use = j
    return st, sport, accumulate_state(folder, st, sport, season, use)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state", help="comma list of state codes (default: all folders)")
    ap.add_argument("--sport", choices=["boys", "girls", "both"], default="both")
    ap.add_argument("--season", default="2026-2027")
    ap.add_argument("--no-stats-tab", action="store_true")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    want = {s.strip().lower() for s in a.state.split(",")} if a.state else None
    sports = ["boys", "girls"] if a.sport == "both" else [a.sport]
    jobs = []
    for name in sorted(os.listdir(ROOT)):
        folder = os.path.join(ROOT, name)
        if not os.path.isdir(folder):
            continue
        for st in sorted({f.split("_")[0] for f in os.listdir(folder) if "_data_gaps_" in f}):
            if not want or st in want:
                jobs += [(folder, st, sp, a.season, not a.no_stats_tab) for sp in sports]
    with ProcessPoolExecutor(a.workers) as ex:
        for st, sp, msg in ex.map(_job, jobs):
            print(f"{st.upper()} {sp:5} {msg}", flush=True)


if __name__ == "__main__":
    main()
