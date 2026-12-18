"""matchups.py - every game of a team (opponent, result, score) as one `matchups` list on its team_total record.

Source: the game rows of `<st>_data_gaps_<sport>_<season>.json` (written by the gap finder from the team schedules, see
schedule_source.py). The same rows give wins / losses, so `matchups` always agrees with them. No box score is needed:
the result and the score come from the schedule, so teams without box scores have matchups too.

One entry per game that is on the team's schedule (stale duplicate contests are left out), sorted by date:

    {"game_id": "<MaxPreps contest id>", "date": "2026-11-21",
     "opponent_team_id": "al/harvest/harvest-christian-eagles/basketball/girls", "opponent_name": "Harvest Christian Eagles",
     "result": "L", "team_score": 41, "opp_score": 55}

  result   "W" | "L" | "T" for a played game, "scheduled" for a game that has no result yet and is today or later,
           "no_result" for a game whose date has passed but that shows no result (not reported / cancelled)
  scores   null until the game has a result

The same game is on both teams' lists, each from its own point of view (W 55-41 on one, L 41-55 on the other), so a
head-to-head of team A against team B is: the entries of A's list whose opponent_team_id is B's team_id.
`game_id` is the identity of an entry (never its position or date: a game can be moved). The list is written into the
Final file as a normal list; Pinecone keeps it as one JSON text in the metadata field `matchups`.
"""
import datetime as dt
import json
import os

FIELD = "matchups"


def _today():
    return dt.date.today().isoformat()


def build(gaps_path, names=None, today=None):
    """-> {team_id: [entry, ...]} from the gap-finder rows. `names` = {team_id: name} (the master-list name wins over
    the name on the schedule, so the opponent is spelled the same as in its own record)."""
    if not os.path.exists(gaps_path):
        return {}
    today = today or _today()
    names = names or {}
    with open(gaps_path, encoding="utf-8") as f:
        rows = json.load(f).get("games", [])
    out, seen = {}, set()
    for r in rows:
        if not r.get("on_schedule", True) or r.get("duplicate_of"):
            continue
        tid, gid = r.get("team_id"), r.get("contest_id")
        if not tid or not gid or (tid, gid) in seen:
            continue
        seen.add((tid, gid))
        res = r.get("result") if r.get("result") in ("W", "L", "T") else None
        date = r.get("game_date") or ""
        opp = r.get("opponent_team_id")
        a, b = r.get("team_score"), r.get("opponent_score")
        out.setdefault(tid, []).append({
            "game_id": gid,
            "date": date,
            "opponent_team_id": opp,
            "opponent_name": names.get(opp) or r.get("opponent_team_name"),
            "result": res or ("scheduled" if date >= today else "no_result"),
            "team_score": a if res and isinstance(a, int) else None,
            "opp_score": b if res and isinstance(b, int) else None,
        })
    for lst in out.values():
        lst.sort(key=lambda e: (e["date"], e["game_id"]))
    return out


def apply_matchups(final_path, gaps_path, today=None):
    """Write `matchups` (last field) into every team_total record. Returns (teams, teams_with_games, games)."""
    with open(final_path, encoding="utf-8") as f:
        recs = json.load(f)
    names = {r["team_id"]: r["team_name"] for r in recs if r.get("record_type") == "team_total" and r.get("team_name")}
    by_team = build(gaps_path, names, today)
    n = with_games = games = 0
    for i, r in enumerate(recs):
        if r.get("record_type") != "team_total":
            continue
        lst = by_team.get(r.get("team_id"), [])
        out = {k: v for k, v in r.items() if k != FIELD}
        out[FIELD] = lst
        recs[i] = out
        n += 1
        with_games += 1 if lst else 0
        games += len(lst)
    tmp = final_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(recs, f, indent=4, ensure_ascii=False)
    os.replace(tmp, final_path)
    return n, with_games, games
