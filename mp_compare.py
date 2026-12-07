"""mp_compare.py - how close is OUR power rating to MaxPreps' own rating/rank? (reference check, changes nothing)

For every state + sport it takes the team_total records that have both our power_rating and MaxPreps' mp_rating and
prints the Spearman rank correlation (1.0 = same order), split by our power_confidence, plus the teams where the two
orders disagree the most.
    python mp_compare.py                  # all Final files in 'Scraped data 2026-27'
    python mp_compare.py --root <folder> --states TX,AL --top 10
"""
import argparse
import glob
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))


def ranks(vals):
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    r = [0.0] * len(vals)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return r


def spearman(a, b):
    if len(a) < 3:
        return None
    ra, rb = ranks(a), ranks(b)
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    den = (sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb)) ** 0.5
    return num / den if den else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=os.path.join(HERE, "Scraped data 2026-27"))
    ap.add_argument("--states")
    ap.add_argument("--top", type=int, default=0, help="also list the N biggest disagreements per file")
    a = ap.parse_args()
    want = {s.strip().lower() for s in a.states.split(",")} if a.states else None
    tot = {"all": ([], []), "low": ([], []), "medium": ([], []), "high": ([], [])}
    print(f"{'file':34}{'teams':>7}{'all':>7}{'low':>7}{'medium':>8}{'high':>7}")
    for f in sorted(glob.glob(os.path.join(a.root, "*", "Final_*_accumulated_*.json"))):
        m = re.match(r"Final_([a-z]{2})_accumulated_(boys|girls)_", os.path.basename(f))
        if not m or (want and m.group(1) not in want):
            continue
        recs = [r for r in json.load(open(f, encoding="utf-8")) if r.get("record_type") == "team_total"
                and r.get("power_rating") is not None and r.get("mp_rating") is not None]
        by = {"all": recs}
        for c in ("low", "medium", "high"):
            by[c] = [r for r in recs if r.get("power_confidence") == c]
        cells = []
        for k, rs in by.items():
            x, y = [r["power_rating"] for r in rs], [r["mp_rating"] for r in rs]
            tot[k][0].extend(x); tot[k][1].extend(y)
            s = spearman(x, y)
            cells.append(f"{s:7.2f}" if s is not None else f"{'-':>7}")
        print(f"{m.group(1).upper()} {m.group(2):5}{'':26}{len(recs):>7}" + "".join(cells))
        if a.top and len(recs) > 5:
            ro = ranks([-r["power_rating"] for r in recs])
            rm = ranks([r["mp_rank_state"] for r in recs])
            for i in sorted(range(len(recs)), key=lambda i: -abs(ro[i] - rm[i]))[:a.top]:
                r = recs[i]
                print(f"    {r['team_name'][:28]:28} our #{int(ro[i])} (rating {r['power_rating']}, conf {r['power_confidence']}, "
                      f"games {r.get('power_games')})  MaxPreps #{r['mp_rank_state']} (rating {r['mp_rating']})")
    print("ALL STATES: " + "  ".join(f"{k} {spearman(*v):.2f} (n={len(v[0])})" for k, v in tot.items() if len(v[0]) > 2))


if __name__ == "__main__":
    main()
