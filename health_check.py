"""health_check.py - "is today's data safe to ingest?"  Prints OK / WARN / NOT OK with the reasons.

Run it after pulling the day's Final files (pull_from_github.py) and BEFORE ingesting them anywhere:

    python health_check.py                      # current Final files vs the files the last pull replaced
    python health_check.py --run-id 123456789   # also read that GitHub Actions run's log (needs the `gh` CLI)
    python health_check.py --run-id none        # skip the log check
    python health_check.py --prev "<folder>"    # compare with another snapshot folder

What it checks (thresholds are constants below):
  1. FILES     every expected Final file is there, no file lost, no file shrank.
  2. FIELDS    level / power / mp_ fields on every team record, power_rating never empty, no duplicate ids.
  3. REGRESS   compared with the previous snapshot: wins+losses, power_games, total_games_scheduled, GP and the number
               of teams may only grow in-season. A drop on many teams = a scrape problem (e.g. schedules not read).
  4. VOLUME    new box scores today (run report SUCCESS delta) vs the usual daily number; too few / too many / none.
               Box scores up but wins+losses not = results (schedules) were not refreshed.
  5. COVERAGE  share of teams with a MaxPreps rank (mp_rank_state) did not collapse.
  6. RUN LOG   (with --run-id) run success, every state rc=0 (rc=124 = timed out), no [ABORT], few schedule warnings
               and HTML-fallback ("anchor links") lines, run length.
Verdict:  NOT OK = do not ingest.  WARN = ingest only after looking at the notes.  OK = nothing found.
Exit code: 0 OK, 1 WARN, 2 NOT OK.  The report is also saved to <data>/_health/health_<date>.md.
"""
import argparse
import datetime as dt
import glob
import json
import os
import re
import statistics
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "Scraped data 2026-27")
REPO = "ahsanfarooq1/Maxprep_daily-_scraping_workflow_26-27"

EXPECTED_MIN_FILES = 58            # 60 once Wyoming has data
POWER_FIELDS = ("power_rating", "power_rating_pct", "power_games", "power_basis", "power_confidence")
LEVEL_FIELDS = ("level", "level_source")
MP_FIELDS = ("mp_rank_state", "mp_rating", "mp_strength")
WL_DROP_WARN, WL_DROP_FAIL = 0.005, 0.02          # share of teams whose wins+losses went DOWN
PG_DROP_WARN, PG_DROP_FAIL = 0.005, 0.02          # ... power_games went DOWN
SCHED_DROP_WARN, SCHED_DROP_FAIL = 0.05, 0.25     # ... total_games_scheduled went DOWN (games do leave schedules)
TEAMS_LOST_WARN, TEAMS_LOST_FAIL = 0.002, 0.01
GP_DROP_FAIL = 0.001                              # total GP may not fall
RESULTS_STALL_SUCCESS = 500                       # new box scores ...
RESULTS_STALL_SHARE = 0.05                        # ... but fewer teams than this share gained wins+losses
VOLUME_LOW, VOLUME_HIGH = 0.25, 2.5               # new box scores vs the median of recent days
MP_COVERAGE_DROP_WARN = 0.10
SCHED_WARN_LINES, ANCHOR_WARN_LINES = 20, 50


class Report:
    def __init__(self):
        self.items = []                              # (level, area, text)

    def add(self, level, area, text):
        self.items.append((level, area, text))

    def verdict(self):
        lv = {i[0] for i in self.items}
        return "NOT OK" if "FAIL" in lv else "WARN" if "WARN" in lv else "OK"


def load_final(folder):
    """{file name: {team_id: team_total record}}, {file name: [all records]}"""
    teams, recs = {}, {}
    for f in sorted(glob.glob(os.path.join(folder, "*", "Final_*_accumulated_*.json"))):
        r = json.load(open(f, encoding="utf-8"))
        n = os.path.basename(f)
        recs[n] = r
        teams[n] = {x["team_id"]: x for x in r if x.get("record_type") == "team_total"}
    return teams, recs


def latest_backup(root):
    ds = [d for d in glob.glob(os.path.join(root, "_pull_backup", "*")) if os.path.isdir(d)]
    return max(ds) if ds else None


def pct(a, b):
    return f"{100.0 * a / b:.2f}%" if b else "n/a"


def check_files_fields(rep, new_t, new_r):
    n = len(new_t)
    if n < EXPECTED_MIN_FILES:
        rep.add("FAIL", "FILES", f"only {n} Final files (expected at least {EXPECTED_MIN_FILES})")
    else:
        rep.add("OK", "FILES", f"{n} Final files")
    bad_fields, dup, power_null = [], [], 0
    for name, recs in new_r.items():
        missing = [k for k in LEVEL_FIELDS + POWER_FIELDS + MP_FIELDS if not all(k in x for x in recs if x.get("record_type") == "team_total")]
        if missing:
            bad_fields.append(f"{name}: {', '.join(missing)}")
        ids = [(x["team_id"], x["record_type"], x.get("Name")) for x in recs]
        if len(ids) != len(set(ids)):
            dup.append(name)
        power_null += sum(1 for x in new_t[name].values() if x.get("power_rating") is None)
    if bad_fields:
        rep.add("FAIL", "FIELDS", f"fields missing in {len(bad_fields)} files: " + "; ".join(bad_fields[:4]))
    else:
        rep.add("OK", "FIELDS", "level / power / mp_ fields present on every team record")
    if power_null:
        rep.add("FAIL", "FIELDS", f"{power_null} team records have an empty power_rating")
    if dup:
        rep.add("FAIL", "FIELDS", f"duplicate record ids in {len(dup)} files: {', '.join(dup[:4])} (would collide in Pinecone)")
    else:
        rep.add("OK", "FIELDS", "no duplicate record ids")


def check_regressions(rep, new_t, prev_t):
    c = dict(teams=0, lost=0, wl_up=0, wl_down=0, pg_down=0, sched_down=0, gp_new=0, gp_old=0, mp_new=0, mp_old=0)
    worst = []
    compared = 0
    for name, nt in new_t.items():
        pt = prev_t.get(name)
        if not pt:
            continue
        compared += 1
        c["lost"] += sum(1 for k in pt if k not in nt)
        for k, o in pt.items():
            n = nt.get(k)
            if not n:
                continue
            c["teams"] += 1
            wl = lambda d: (d.get("wins") or 0) + (d.get("losses") or 0)
            if wl(n) > wl(o):
                c["wl_up"] += 1
            elif wl(n) < wl(o):
                c["wl_down"] += 1
                worst.append(f"{n.get('team_name')} ({k.split('/')[0].upper()}) W+L {wl(o)}->{wl(n)}")
            if (n.get("power_games") or 0) < (o.get("power_games") or 0):
                c["pg_down"] += 1
            if (n.get("total_games_scheduled") or 0) < (o.get("total_games_scheduled") or 0):
                c["sched_down"] += 1
            c["gp_new"] += n.get("GP") or 0
            c["gp_old"] += o.get("GP") or 0
            c["mp_new"] += n.get("mp_rank_state") is not None
            c["mp_old"] += o.get("mp_rank_state") is not None
    if not compared:
        rep.add("WARN", "REGRESS", "no previous snapshot to compare with (first run, or the last pull replaced nothing)")
        return c
    t = max(c["teams"], 1)
    rep.add("OK", "REGRESS", f"compared {c['teams']} teams in {compared} files with the previous snapshot")
    for key, label, warn, fail in (("wl_down", "wins+losses went DOWN", WL_DROP_WARN, WL_DROP_FAIL),
                                   ("pg_down", "power_games went DOWN", PG_DROP_WARN, PG_DROP_FAIL),
                                   ("sched_down", "total_games_scheduled went DOWN", SCHED_DROP_WARN, SCHED_DROP_FAIL)):
        share = c[key] / t
        lvl = "FAIL" if share > fail else "WARN" if share > warn else "OK"
        extra = f"  e.g. {'; '.join(worst[:3])}" if key == "wl_down" and worst and lvl != "OK" else ""
        rep.add(lvl, "REGRESS", f"{label} on {c[key]} teams ({pct(c[key], t)}){extra}")
    share = c["lost"] / max(c["teams"] + c["lost"], 1)
    rep.add("FAIL" if share > TEAMS_LOST_FAIL else "WARN" if share > TEAMS_LOST_WARN else "OK", "REGRESS",
            f"{c['lost']} teams of the previous snapshot are gone ({pct(c['lost'], c['teams'] + c['lost'])})")
    if c["gp_old"] and (c["gp_old"] - c["gp_new"]) / c["gp_old"] > GP_DROP_FAIL:
        rep.add("FAIL", "REGRESS", f"total GP fell: {c['gp_old']} -> {c['gp_new']}")
    else:
        rep.add("OK", "REGRESS", f"total GP {c['gp_old']} -> {c['gp_new']}")
    if c["mp_old"] and (c["mp_old"] - c["mp_new"]) / c["mp_old"] > MP_COVERAGE_DROP_WARN:
        rep.add("WARN", "COVERAGE", f"teams with a MaxPreps rank fell: {c['mp_old']} -> {c['mp_new']}")
    else:
        rep.add("OK", "COVERAGE", f"teams with a MaxPreps rank: {c['mp_old']} -> {c['mp_new']}")
    return c


def run_reports(root):
    out = []
    for f in sorted(glob.glob(os.path.join(root, "_reports", "run_report_*.json"))):
        d = json.load(open(f, encoding="utf-8"))
        s = sum(v["status"].get("SUCCESS", 0) for v in d["states_sports"].values())
        out.append((d["date"], s, d.get("final_files"), d.get("regressions", [])))
    return out


def check_volume(rep, root, reg):
    rr = run_reports(root)
    if len(rr) < 3:
        rep.add("WARN", "VOLUME", "not enough run reports to judge the box-score volume")
        return
    def per_day(i):                                  # reports can be several days apart: use the daily rate
        days = max((dt.date.fromisoformat(rr[i][0]) - dt.date.fromisoformat(rr[i - 1][0])).days, 1)
        return (rr[i][1] - rr[i - 1][1]) / days
    deltas = [(rr[i][0], int(per_day(i))) for i in range(1, len(rr))]
    today, d_today = deltas[-1]
    recent = [d for _, d in deltas[-8:-1] if d > 0]
    med = statistics.median(recent) if recent else None
    msg = f"new box scores per day in the latest run report ({today}): {d_today}" + (f" (usual ~{int(med)}/day)" if med else "")
    if d_today <= 0:
        rep.add("FAIL", "VOLUME", msg + " - NO new box scores")
    elif med and d_today < VOLUME_LOW * med:
        rep.add("WARN", "VOLUME", msg + " - much fewer than usual (scraper blocked? games not played?)")
    elif med and d_today > VOLUME_HIGH * med:
        if reg and reg["teams"] and reg["wl_up"] / reg["teams"] >= RESULTS_STALL_SHARE * 2:
            rep.add("OK", "VOLUME", msg + f" - more than usual, but wins+losses also grew on "
                                          f"{pct(reg['wl_up'], reg['teams'])} of teams, so it is consistent (big game day)")
        else:
            rep.add("WARN", "VOLUME", msg + " - much more than usual (big game day, or the same games re-counted)")
    else:
        rep.add("OK", "VOLUME", msg)
    if rr[-1][3]:
        rep.add("WARN", "VOLUME", f"the run's own regression check reported {len(rr[-1][3])} item(s): {rr[-1][3][0]}")
    if reg and reg["teams"] and d_today > RESULTS_STALL_SUCCESS and reg["wl_up"] / reg["teams"] < RESULTS_STALL_SHARE:
        rep.add("FAIL", "VOLUME", f"{d_today} new box scores but only {reg['wl_up']} teams gained wins+losses "
                                  f"({pct(reg['wl_up'], reg['teams'])}): results / schedules were not refreshed")


def gh(*args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    return r.stdout if r.returncode == 0 else ""


def check_run_log(rep, run_id):
    if run_id == "none":
        return
    if run_id == "auto":
        out = gh("run", "list", "-R", REPO, "-L", "1", "--json", "databaseId")
        try:
            run_id = str(json.loads(out)[0]["databaseId"])
        except Exception:
            rep.add("WARN", "RUN LOG", "could not find the latest run with `gh` (not installed / not logged in); log not checked")
            return
    info = gh("run", "view", run_id, "-R", REPO, "--json", "status,conclusion,createdAt,updatedAt")
    try:
        j = json.loads(info)
    except Exception:
        rep.add("WARN", "RUN LOG", f"could not read run {run_id}")
        return
    if j["status"] != "completed" or j["conclusion"] != "success":
        rep.add("FAIL", "RUN LOG", f"run {run_id} is {j['status']} / {j['conclusion'] or '-'}")
    mins = (dt.datetime.fromisoformat(j["updatedAt"].replace("Z", "+00:00")) -
            dt.datetime.fromisoformat(j["createdAt"].replace("Z", "+00:00"))).total_seconds() / 60
    log = gh("run", "view", run_id, "-R", REPO, "--log")
    if not log:
        rep.add("WARN", "RUN LOG", f"run {run_id}: log not available")
        return
    rcs = re.findall(r"\b(\d\d:\d\d:\d\d) ([A-Z]{2}) rc=(\d+) \((\d+)s\)", log)
    bad = sorted({f"{st} rc={rc}" for _, st, rc, _ in rcs if rc != "0"})
    done = {st for _, st, _, _ in rcs}
    if bad:
        rep.add("FAIL", "RUN LOG", f"run {run_id}: states that did not finish cleanly: {', '.join(bad)}"
                                   + ("  (rc=124 = hit the 120 min limit)" if any("124" in b for b in bad) else ""))
    else:
        rep.add("OK", "RUN LOG", f"run {run_id}: {len(done)} states, all rc=0, {mins:.0f} min")
    n_abort = log.count("[ABORT]")
    if n_abort:
        rep.add("FAIL", "RUN LOG", f"{n_abort} [ABORT] lines (a state found no schedule at all)")
    n_sched = len(re.findall(r"schedule fetch failed|schedule page \d{3} for", log))
    n_anchor = log.count("anchor links")
    if n_sched > SCHED_WARN_LINES or n_anchor > ANCHOR_WARN_LINES:
        rep.add("WARN", "RUN LOG", f"schedule problems in the log: {n_sched} fetch failures, {n_anchor} HTML-fallback lines "
                                   f"(results may be missing for those teams)")
    else:
        rep.add("OK", "RUN LOG", f"schedule fetch failures {n_sched}, HTML-fallback lines {n_anchor}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=ROOT)
    ap.add_argument("--prev", help="previous snapshot folder (default: newest _pull_backup/<timestamp>)")
    ap.add_argument("--run-id", default="auto", help="GitHub Actions run id, 'auto' (latest) or 'none'")
    a = ap.parse_args()
    rep = Report()
    new_t, new_r = load_final(a.root)
    prev_dir = a.prev or latest_backup(a.root)
    prev_t = load_final(prev_dir)[0] if prev_dir and os.path.isdir(prev_dir) else {}
    check_files_fields(rep, new_t, new_r)
    reg = check_regressions(rep, new_t, prev_t)
    check_volume(rep, a.root, reg)
    check_run_log(rep, a.run_id)

    v = rep.verdict()
    teams = sum(len(t) for t in new_t.values())
    lines = [f"# Data health check - {dt.date.today()}", "",
             f"## VERDICT: {v}" + {"OK": "  (safe to ingest)", "WARN": "  (read the notes before ingesting)",
                                  "NOT OK": "  (DO NOT ingest)"}[v], "",
             f"{len(new_t)} Final files, {teams} teams; compared with: {os.path.basename(prev_dir) if prev_dir else 'nothing'}", ""]
    for lv in ("FAIL", "WARN", "OK"):
        for level, area, text in rep.items:
            if level == lv:
                lines.append(f"- [{level:4}] {area:9} {text}")
    out = "\n".join(lines)
    print(out)
    d = os.path.join(a.root, "_health")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"health_{dt.date.today()}.md"), "w", encoding="utf-8") as f:
        f.write(out + "\n")
    sys.exit({"OK": 0, "WARN": 1, "NOT OK": 2}[v])


if __name__ == "__main__":
    main()
