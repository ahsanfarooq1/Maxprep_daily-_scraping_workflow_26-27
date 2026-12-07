"""mp_rankings.py - MaxPreps' own state ranking (rank, rating, strength) for every team, written into the Final files.

Source: the public state rankings list, e.g. https://www.maxpreps.com/tx/basketball/rankings/1/ (boys) and
https://www.maxpreps.com/tx/basketball/girls/rankings/1/ (girls), 25 teams per page. Each row carries
rank, rating ("Rating" column), strength ("Str." column) and overall record ("Ovr.").
Cheap: ~40 pages for a big state, 1-3 pages for a small one, so it is refreshed on EVERY run.

Stored per state + sport (kept in git, small):
    <State>/{st}_mp_rankings_{sport}_2026_2027.json

Fields written into EVERY record (team_total + players) of the Final file, right after the power fields.
They are reference values: they never change power_rank / power_rating.
    mp_rank_state       MaxPreps state rank (1 = best)
    mp_rank_state_total number of ranked teams in the state (so a rank can be turned into a percentile)
    mp_rating           MaxPreps "Rating"
    mp_strength         MaxPreps "Str." (strength of schedule)
    mp_record           MaxPreps "Ovr." record, e.g. "9-1-0"
    mp_updated          when MaxPreps last recalculated this ranking (their timestamp)
Teams MaxPreps does not rank (too few games, not listed) get null.

    python mp_rankings.py                      # all states, both sports: fetch + rewrite the Final files
    python mp_rankings.py --states TX,AL --sport boys
    python mp_rankings.py --apply-only         # no web requests: only rewrite the Final files from the stored data
Needs the VPN only for the fetch.
"""
import argparse
import json
import math
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import wf_core
from wf_core import log, now_str

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "Scraped data 2026-27")
PAGE_SIZE = 25
MP_FIELDS = ("mp_rank_state", "mp_rank_state_total", "mp_rating", "mp_strength", "mp_record", "mp_updated")


def rankings_path(folder, st, sport, season="2026-2027"):
    return os.path.join(folder, f"{st.lower()}_mp_rankings_{sport}_{wf_core.season_filename(season)}.json")


def list_url(st, sport, page):
    mid = "basketball/girls" if sport == "girls" else "basketball"
    return f"https://www.maxpreps.com/{st.lower()}/{mid}/rankings/{page}/"


def team_id_of(team_url):
    return re.sub(r"^https?://(?:www\.)?maxpreps\.com/", "", team_url or "", flags=re.I).rstrip("/")


def parse_page(html):
    """-> (rows, total_count, last_updated, season_label) from one rankings page ([] when the data is not there)."""
    i = html.find('"rankingsListData"')
    if i < 0:
        return [], 0, "", ""
    seg = html[i:]
    total = re.search(r'"totalCount":(\d+)', seg)
    upd = re.search(r'"lastUpdated":"([^"]*)"', seg)
    label = re.search(r'"sportSeasonName":"([^"]*)"', seg)
    j = seg.find('"rankings":[')
    if j < 0:
        return [], 0, "", ""
    rows, _ = json.JSONDecoder().raw_decode(seg[j + len('"rankings":'):])
    return rows, int(total.group(1)) if total else 0, upd.group(1) if upd else "", label.group(1) if label else ""


def fetch_page(st, sport, page):
    """-> (rows, total, updated, label) or None when it could not be fetched."""
    bx, _ = wf_core.legacy()
    for attempt in range(3):
        try:
            status, text, _ = bx._http_get_page(list_url(st, sport, page), timeout=30)
        except Exception:
            time.sleep(1 + attempt)
            continue
        if status == 200 and text:
            return parse_page(text)
        if status in (403, 404):
            return None
        time.sleep(1 + attempt)
    return None


def fetch_state(st, sport, workers=4, fetcher=None):
    """-> (teams {team_id: {...}}, total, updated, label); raises RuntimeError when nothing could be read."""
    fetch = fetcher or (lambda p: fetch_page(st, sport, p))
    first = fetch(1)
    if not first or not first[0]:
        raise RuntimeError("rankings page 1 not readable (VPN off / blocked / not published)")
    rows, total, updated, label = first
    pages = max(1, math.ceil(total / PAGE_SIZE))
    allrows = list(rows)
    if pages > 1:
        with ThreadPoolExecutor(workers) as ex:
            for res in ex.map(fetch, range(2, pages + 1)):
                if res and res[0]:
                    allrows += res[0]
    teams = {}
    for r in allrows:
        tid = team_id_of(r.get("teamLink"))
        if tid and r.get("rank") is not None:
            teams[tid] = {"rank": r["rank"], "rating": r.get("rating"), "strength": r.get("strength"),
                          "overall": r.get("overall"), "updated": r.get("lastUpdated")}
    return teams, total, updated, label


def load(folder, st, sport, season="2026-2027"):
    p = rankings_path(folder, st, sport, season)
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log(f"[WARN] unreadable MaxPreps-rankings file ignored ({e})")
    return {}


def ensure_rankings(folder, st, sport, season, workers=4, fetcher=None):
    """Fetch the state ranking and store it. On any failure the older stored data is kept. One-line summary."""
    try:
        teams, total, updated, label = fetch_state(st, sport, workers, fetcher)
    except Exception as e:
        have = len(load(folder, st, sport, season).get("teams", {}))
        return f"MaxPreps rankings {st.upper()} {sport}: not updated ({e}); keeping {have} stored teams"
    if total and len(teams) < 0.9 * total:        # pages missing: keep the old file rather than a half-empty one
        have = len(load(folder, st, sport, season).get("teams", {}))
        return (f"MaxPreps rankings {st.upper()} {sport}: only {len(teams)}/{total} teams readable - "
                f"not updated; keeping {have} stored teams")
    out = {"fetched_at": now_str(), "mp_updated": updated, "season_label": label, "total": total or len(teams),
           "teams": teams}
    p = rankings_path(folder, st, sport, season)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    os.replace(tmp, p)
    return f"MaxPreps rankings {st.upper()} {sport}: {len(teams)}/{total} teams ranked (MaxPreps updated {updated})"


def apply_rankings(final_path, folder, st, sport, season="2026-2027"):
    """Write the mp_* fields after the power fields of every record. Returns (records, records_with_rank)."""
    data = load(folder, st, sport, season)
    teams, total, upd = data.get("teams", {}), data.get("total"), data.get("mp_updated")
    with open(final_path, encoding="utf-8") as f:
        recs = json.load(f)
    n = got = 0
    for i, r in enumerate(recs):
        e = teams.get(r.get("team_id"))
        extra = {"mp_rank_state": e["rank"] if e else None, "mp_rank_state_total": total if e else None,
                 "mp_rating": e["rating"] if e else None, "mp_strength": e["strength"] if e else None,
                 "mp_record": e["overall"] if e else None, "mp_updated": (e.get("updated") or upd) if e else None}
        out = {k: v for k, v in r.items() if k not in extra}
        anchor = "power_rating_pct" if "power_rating_pct" in out else (
            "power_confidence" if "power_confidence" in out else None)
        if anchor:                                           # keep them right after the power block
            out = {}
            for k, v in r.items():
                if k in extra:
                    continue
                out[k] = v
                if k == anchor:
                    out.update(extra)
        else:
            out.update(extra)
        recs[i] = out
        n += 1
        got += 1 if e else 0
    tmp = final_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(recs, f, indent=4, ensure_ascii=False)
    os.replace(tmp, final_path)
    return n, got


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-root", default=ROOT)
    ap.add_argument("--states")
    ap.add_argument("--sport", choices=["boys", "girls", "both"], default="both")
    ap.add_argument("--season", default="2026-2027")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--apply-only", action="store_true")
    a = ap.parse_args()
    sys.path.insert(0, HERE)
    from run_daily import STATES
    from stats_tab import final_path_for
    codes = [c.strip().upper() for c in a.states.split(",")] if a.states else list(STATES)
    sports = ["boys", "girls"] if a.sport == "both" else [a.sport]
    for code in codes:
        folder = os.path.join(a.data_root, STATES[code])
        os.makedirs(folder, exist_ok=True)
        for sp in sports:
            if not a.apply_only:
                print(ensure_rankings(folder, code, sp, a.season, a.workers), flush=True)
            final = final_path_for(folder, code, sp, a.season)
            if os.path.exists(final):
                n, g = apply_rankings(final, folder, code, sp, a.season)
                print(f"  {os.path.basename(final)}: mp fields on {n} records ({g} with a MaxPreps rank)", flush=True)


if __name__ == "__main__":
    main()
