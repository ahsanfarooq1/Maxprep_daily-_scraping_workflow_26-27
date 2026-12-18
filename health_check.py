"""health_check.py - "is today's data safe to ingest?"  Prints OK / WARN / NOT OK with the reasons.

Run it after pulling the day's Final files (pull_from_github.py) and BEFORE ingesting them anywhere:

    python health_check.py                      # current Final files vs the files the last pull replaced
    python health_check.py --run-id 123456789   # also read that GitHub Actions run's log (needs the `gh` CLI)
    python health_check.py --run-id none        # skip the log check
    python health_check.py --prev "<folder>"    # compare with another snapshot folder
  In GitHub Actions (daily-2026-27.yml, before "Commit data"):
    python health_check.py --prev-git --logs-dir auto --run-id none --summary-md "$GITHUB_STEP_SUMMARY" --annotate
      --prev-git     previous snapshot = the Final files of git HEAD (= the last commit, i.e. yesterday's data)
      --logs-dir     read the run's own logs (_logs/<newest day>/: _run_summary.log + one log per state)
      --summary-md   append the report to the job summary          --annotate  ::error / ::warning / ::notice lines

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
MATCHUP_FIELD = "matchups"   # list of games per team (matchups.py); must agree with wins / losses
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


KEEP = ("team_name", "wins", "losses", "power_games", "total_games_scheduled", "GP", "mp_rank_state", "power_rating")


def scan(records):
    """-> ({team_id: small team record}, missing field names, has duplicate ids, empty power_rating count).
    Only a few fields per team are kept so that all 58 files fit in memory on a small runner."""
    teams, ids, miss, pnull = {}, set(), set(), 0
    dup = False
    need = LEVEL_FIELDS + POWER_FIELDS + MP_FIELDS + (MATCHUP_FIELD,)
    wl_bad = 0
    for x in records:
        key = (x["team_id"], x["record_type"], x.get("Name"))
        if key in ids:
            dup = True
        ids.add(key)
        if x.get("record_type") != "team_total":
            continue
        miss.update(k for k in need if k not in x)
        pnull += x.get("power_rating") is None
        m = x.get(MATCHUP_FIELD)
        if isinstance(m, list):                          # played games in the list must equal wins / losses
            w = sum(1 for e in m if e.get("result") == "W")
            l = sum(1 for e in m if e.get("result") == "L")
            wl_bad += (w != x.get("wins")) or (l != x.get("losses"))
        teams[x["team_id"]] = {k: x.get(k) for k in KEEP}
    if wl_bad:
        miss.add(f"matchups disagree with wins/losses on {wl_bad} teams")
    return teams, miss, dup, pnull


def load_final(folder):
    """{file name: team dict}, {file name: (missing, dup, power_null)} for the Final files under folder/<State>/"""
    teams, info = {}, {}
    for f in sorted(glob.glob(os.path.join(folder, "*", "Final_*_accumulated_*.json"))):
        t, miss, dup, pn = scan(json.load(open(f, encoding="utf-8")))
        n = os.path.basename(f)
        teams[n], info[n] = t, (miss, dup, pn)
    return teams, info


def load_final_git(root, rev="HEAD"):
    """Same as load_final for the Final files of a git revision (the previous commit in GitHub Actions)."""
    rel = os.path.relpath(root, os.getcwd()).replace(os.sep, "/")
    r = subprocess.run(["git", "ls-tree", "-r", "--name-only", rev, "--", rel], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    teams = {}
    for path in r.stdout.splitlines():
        n = os.path.basename(path)
        if not re.match(r"Final_[a-z]{2}_accumulated_(boys|girls)_\d\d_\d\d\.json$", n):
            continue
        blob = subprocess.run(["git", "show", f"{rev}:{path}"], capture_output=True)
        if blob.returncode == 0:
            teams[n] = scan(json.loads(blob.stdout.decode("utf-8")))[0]
    return teams


def latest_backup(root):
    ds = [d for d in glob.glob(os.path.join(root, "_pull_backup", "*")) if os.path.isdir(d)]
    return max(ds) if ds else None


def pct(a, b):
    return f"{100.0 * a / b:.2f}%" if b else "n/a"


def check_files_fields(rep, new_t, info):
    n = len(new_t)
    if n < EXPECTED_MIN_FILES:
        rep.add("FAIL", "FILES", f"only {n} Final files (expected at least {EXPECTED_MIN_FILES})")
    else:
        rep.add("OK", "FILES", f"{n} Final files")
    bad_fields = [f"{name}: {', '.join(sorted(m))}" for name, (m, _d, _p) in info.items() if m]
    dup = [name for name, (_m, d, _p) in info.items() if d]
    power_null = sum(p for _m, _d, p in info.values())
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


def check_local_logs(rep, root, logs_dir):
    """The run's own logs on disk: _logs/<day>/_run_summary.log (rc per state) and one <ST>.log per state."""
    if logs_dir == "auto":
        days = sorted(d for d in glob.glob(os.path.join(root, "_logs", "*")) if os.path.isdir(d))
        logs_dir = days[-1] if days else None
    if not logs_dir or not os.path.isdir(logs_dir):
        rep.add("WARN", "RUN LOG", "no run logs found on disk; log not checked")
        return
    summ = os.path.join(logs_dir, "_run_summary.log")
    text = open(summ, encoding="utf-8", errors="replace").read() if os.path.exists(summ) else ""
    rcs = re.findall(r"\b\d\d:\d\d:\d\d ([A-Z]{2}) rc=(\d+) \((\d+)s\)", text)
    bad = sorted({f"{st} rc={rc}" for st, rc, _ in rcs if rc != "0"})
    if not rcs:
        rep.add("WARN", "RUN LOG", f"no state results in {os.path.basename(logs_dir)}/_run_summary.log")
    elif bad:
        rep.add("FAIL", "RUN LOG", f"states that did not finish cleanly: {', '.join(bad)}"
                                   + ("  (rc=124 = hit the state time limit)" if any("=124" in b for b in bad) else ""))
    else:
        rep.add("OK", "RUN LOG", f"{len({s for s, _, _ in rcs})} states, all rc=0, slowest {max(int(t) for _, _, t in rcs)}s")
    n_abort = n_sched = n_anchor = n_tb = 0
    worst = []
    for f in glob.glob(os.path.join(logs_dir, "??.log")):
        t = open(f, encoding="utf-8", errors="replace").read()
        sc = len(re.findall(r"schedule fetch failed|schedule page \d{3} for|schedule\.json for .* after \d tries", t))
        an = t.count("anchor links")
        n_abort += t.count("[ABORT]")
        n_sched += sc
        n_anchor += an
        n_tb += t.count("Traceback")
        if sc + an > 5:
            worst.append(f"{os.path.basename(f)[:2]} {sc + an}")
    if n_abort:
        rep.add("FAIL", "RUN LOG", f"{n_abort} [ABORT] lines (a state found no schedule at all)")
    if n_tb:
        rep.add("WARN", "RUN LOG", f"{n_tb} Python tracebacks in the state logs")
    if n_sched > SCHED_WARN_LINES or n_anchor > ANCHOR_WARN_LINES:
        rep.add("WARN", "RUN LOG", f"schedule problems: {n_sched} fetch failures, {n_anchor} HTML-fallback lines "
                                   f"(results may be missing for those teams); worst: {', '.join(sorted(worst)[:6])}")
    else:
        rep.add("OK", "RUN LOG", f"schedule fetch failures {n_sched}, HTML-fallback lines {n_anchor}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=ROOT)
    ap.add_argument("--prev", help="previous snapshot folder (default: newest _pull_backup/<timestamp>)")
    ap.add_argument("--prev-git", action="store_true", help="previous snapshot = Final files of a git revision")
    ap.add_argument("--prev-rev", default="HEAD", help="the revision for --prev-git (default HEAD = the last commit)")
    ap.add_argument("--logs-dir", help="read the run's logs from this folder, or 'auto' = newest _logs/<day>")
    ap.add_argument("--run-id", default="auto", help="GitHub Actions run id, 'auto' (latest) or 'none'")
    ap.add_argument("--summary-md", help="append the report to this file (GITHUB_STEP_SUMMARY)")
    ap.add_argument("--annotate", action="store_true",
                    help="print ::error / ::warning / ::notice lines; exit code 1 only on NOT OK")
    a = ap.parse_args()
    rep = Report()
    new_t, info = load_final(a.root)
    if a.prev_git:
        prev_label, prev_t = f"git {a.prev_rev}", load_final_git(a.root, a.prev_rev)
    else:
        prev_dir = a.prev or latest_backup(a.root)
        prev_label = os.path.basename(prev_dir) if prev_dir else "nothing"
        prev_t = load_final(prev_dir)[0] if prev_dir and os.path.isdir(prev_dir) else {}
    check_files_fields(rep, new_t, info)
    reg = check_regressions(rep, new_t, prev_t)
    check_volume(rep, a.root, reg)
    if a.logs_dir:
        check_local_logs(rep, a.root, a.logs_dir)
    else:
        check_run_log(rep, a.run_id)

    v = rep.verdict()
    teams = sum(len(t) for t in new_t.values())
    lines = [f"# Data health check - {dt.date.today()}", "",
             f"## VERDICT: {v}" + {"OK": "  (safe to ingest)", "WARN": "  (read the notes before ingesting)",
                                  "NOT OK": "  (DO NOT ingest)"}[v], "",
             f"{len(new_t)} Final files, {teams} teams; compared with: {prev_label}", ""]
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
    if a.summary_md:
        with open(a.summary_md, "a", encoding="utf-8") as f:
            f.write("\n" + out.replace("# Data health check", "### Data health check", 1) + "\n")
    if a.annotate:
        for level, area, text in rep.items:
            if level == "FAIL":
                print(f"::error title=Data health NOT OK ({area})::{text}")
            elif level == "WARN":
                print(f"::warning title=Data health ({area})::{text}")
        kind = "error" if v == "NOT OK" else "warning" if v == "WARN" else "notice"
        msg = {"OK": "safe to ingest", "WARN": "read the notes before ingesting", "NOT OK": "DO NOT ingest"}[v]
        print(f"::{kind} title=Data health: {v}::{msg}")
        sys.exit(1 if v == "NOT OK" else 0)
    sys.exit({"OK": 0, "WARN": 1, "NOT OK": 2}[v])


if __name__ == "__main__":
    main()
