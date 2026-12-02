"""power_rank.py - team strength numbers built from the schedule results and from school size (no box scores needed).

Source: the game rows of `<st>_data_gaps_<sport>_<season>.json` (result, team_score, opponent_score - see
schedule_source.py) and the stored levels (level_rank.py -> level_share). Every completed game counts once.

Fields written into every team_total record of the Final file (after win_pct):

  Inside one state + sport, from results only
    power_score          points above an average team of the same state, adjusted for the strength of the opponents
                         (Massey-style; margins capped at MARGIN_CAP; pulled towards 0 when there are few games)
    power_rank           1 = best team of that state + sport; only teams with at least MIN_GAMES rated games
    power_games          completed games behind the numbers (more = more reliable)
    win_pct_vs_similar   wins / games against opponents of similar size (level_share within SIMILAR_SHARE points)

  Comparable between ANY two teams, also from different states
    power_rating         size part + performance part, in points of margin:
                             power_rating = SIZE_POINTS_PER_SHARE * (level_share - 50) + power_performance
                         A team with no games has only the size part; a team without a level counts as middle size
    power_performance    how much better (+) or worse (-) the team plays than its school size predicts; 0 without games.
                         Games are measured against the size expectation, so a win over a much smaller school counts less
    power_basis          "size_only" (no completed game) | "size_and_results"
    power_confidence     "low" (fewer than MIN_GAMES games) | "medium" | "high" (HIGH_GAMES or more games); a team
                         without a level is never above "medium"
    power_rating_pct     power_rating on a 0-100 scale: 100 * normal-curve(power_rating - PCT_MEAN) / PCT_SPREAD),
                         about the share of teams (of all states, same sport) with a lower rating. 50 = median team

Two teams: expected margin of A over B = power_rating(A) - power_rating(B); chance = win_probability(...).
Constants: see CALIBRATION_NOTE (walk-forward back-test: each game predicted only from games before its date).
"""
import json
import math
import os

import team_levels

MARGIN_CAP = 20        # a win or loss counts for at most this many points of margin
RIDGE = 2.0            # shrinkage: like this many extra games in which the team did exactly what its size predicts
MIN_GAMES = 3          # fewer rated games -> no power_rank, confidence "low"
HIGH_GAMES = 8         # this many games or more -> confidence "high"
SIMILAR_SHARE = 20.0   # opponents within +-20 share points (about one level) count as "similar size"
ITERATIONS = 300
NEUTRAL_SHARE = 50.0   # a team without a level share counts as a middle-size team

# CALIBRATION (walk-forward back-test: every game predicted only from games played before its date; constants fitted on
# the first 60% of the predictions): see CALIBRATION_NOTE below.
SIZE_POINTS_PER_SHARE = 0.16   # points of margin one level_share point is worth (about 2.7 points per level)
RATING_SCALE = 1.1             # corrects the shrinkage of the performance part
GAME_SPREAD = 11.0             # typical spread (points) of a capped game margin when both teams have results
SIZE_ONLY_SPREAD = 14.7        # the same spread when neither team has a game (measured on size alone, Texas boys)
# A team without games adds uncertainty about its real strength: spread^2 = GAME_SPREAD^2 + (number of teams without
# games) * UNRATED_VAR, with UNRATED_VAR chosen so that two teams without games give SIZE_ONLY_SPREAD.
UNRATED_VAR = (SIZE_ONLY_SPREAD ** 2 - GAME_SPREAD ** 2) / 2
# Scale of power_rating_pct: fitted on all states (teams with at least MIN_GAMES games); see PCT_NOTE.
PCT_MEAN = 1.2
PCT_SPREAD = 8.8
PCT_NOTE = "fitted 2 Dec 2026 on 13,468 teams with 3+ games in 55 state-sport files (median 1.21, half of the 16-84% range 8.84)"
CALIBRATION_NOTE = "fitted 2 Dec 2026 on Texas boys + girls (8,929 walk-forward predictions); re-check on other states"


# ---------------------------------------------------------------------------------------------------- games
def games_from_gaps(gaps_path):
    """-> [(team_id, opponent_id, team_score, opp_score)], one entry per completed game."""
    if not os.path.exists(gaps_path):
        return []
    with open(gaps_path, encoding="utf-8") as f:
        rows = json.load(f).get("games", [])
    return games_from_rows(rows)


def games_from_rows(rows):
    seen, out = set(), []
    for r in (rows.values() if isinstance(rows, dict) else rows):
        if r.get("duplicate_of") or r.get("on_schedule", True) is False:
            continue
        a, b = r.get("team_score"), r.get("opponent_score")
        if r.get("result") not in ("W", "L", "T") or not isinstance(a, int) or not isinstance(b, int):
            continue
        t, o = r.get("team_id"), r.get("opponent_team_id")
        if not t or not o or t == o:
            continue
        cid = (r.get("contest_id") or "").lower()
        key = cid or f"{r.get('game_date')}|{'|'.join(sorted((t, o)))}"
        if key in seen:                                   # the same game seen from the other team's schedule
            continue
        seen.add(key)
        out.append((t, o, a, b))
    return out


def rate(games, share_fn=None, beta=0.0):
    """Ridge-regularised Massey ratings by Gauss-Seidel. -> ({team: rating}, {team: n_games}).
    With share_fn the margin of each game is first reduced by what the school-size gap predicts
    (beta * share difference), so the rating measures performance relative to size."""
    edges, n = {}, {}
    for t, o, a, b in games:
        m = max(-MARGIN_CAP, min(MARGIN_CAP, a - b))
        if share_fn is not None:
            m -= beta * (share_fn(t) - share_fn(o))
        edges.setdefault(t, []).append((o, m))
        edges.setdefault(o, []).append((t, -m))
        n[t] = n.get(t, 0) + 1
        n[o] = n.get(o, 0) + 1
    r = {t: 0.0 for t in edges}
    for _ in range(ITERATIONS):
        delta = 0.0
        for t, lst in edges.items():
            new = sum(r[o] + m for o, m in lst) / (len(lst) + RIDGE)
            delta = max(delta, abs(new - r[t]))
            r[t] = new
        if delta < 1e-6:
            break
    return r, n


# ---------------------------------------------------------------------------------------------------- level share
class ShareLookup:
    """level_share of any team: own state from `folder`, other states from their sibling folders (lazy, cached)."""

    def __init__(self, folder, st, sport, season="2026-2027"):
        self.root, self.st, self.sport, self.season = os.path.dirname(folder), st.lower(), sport, season
        self.folder = folder
        self.stores, self.cache = {}, {}
        self.stores[self.st] = team_levels.Store(team_levels.levels_path(folder, self.st, sport, season))

    def _store(self, code):
        if code not in self.stores:
            store = None
            try:
                from run_daily import STATES
                name = STATES.get(code.upper())
                if name:
                    p = team_levels.levels_path(os.path.join(self.root, name), code, self.sport, self.season)
                    store = team_levels.Store(p) if os.path.exists(p) else None
            except Exception:
                store = None
            self.stores[code] = store
        return self.stores[code]

    def get(self, team_id):
        if team_id not in self.cache:
            code = (team_id or "").split("/")[0].lower()
            store = self._store(code) if len(code) == 2 else None
            self.cache[team_id] = team_levels.share_of(store, team_id, code.upper()) if store else None
        return self.cache[team_id]

    def own_ids(self):
        return list(self.stores[self.st].teams)


# ---------------------------------------------------------------------------------------------------- calculation
def compute(gaps_path, folder, st, sport, season="2026-2027", games=None):
    """-> {team_id: {8 power fields}} for every team of this state's level store and every team in the games."""
    games = games_from_gaps(gaps_path) if games is None else games
    look = ShareLookup(folder, st, sport, season)
    known = look.get
    share = lambda t: NEUTRAL_SHARE if known(t) is None else known(t)
    raw, n = rate(games) if games else ({}, {})                       # results only
    perf, _ = rate(games, share, SIZE_POINTS_PER_SHARE) if games else ({}, {})   # relative to what size predicts
    sim = {}
    for t, o, a, b in games:
        for me, other, mine, theirs in ((t, o, a, b), (o, t, b, a)):
            s1, s2 = known(me), known(other)
            if s1 is None or s2 is None or abs(s1 - s2) > SIMILAR_SHARE or mine == theirs:
                continue
            w = sim.setdefault(me, [0, 0])
            w[0] += 1 if mine > theirs else 0
            w[1] += 1
    own = set(look.own_ids())
    ranked = sorted((tid for tid in own if n.get(tid, 0) >= MIN_GAMES), key=lambda x: -raw.get(x, 0.0))
    pos = {tid: i + 1 for i, tid in enumerate(ranked)}
    out = {}
    for tid in own | set(n):
        g = n.get(tid, 0)
        size_part = SIZE_POINTS_PER_SHARE * (share(tid) - NEUTRAL_SHARE)
        performance = RATING_SCALE * perf.get(tid, 0.0)
        conf = "low" if g < MIN_GAMES else "medium" if g < HIGH_GAMES else "high"
        if conf == "high" and known(tid) is None:
            conf = "medium"
        w = sim.get(tid)
        out[tid] = {
            "power_score": round(raw[tid], 2) if tid in raw else None,
            "power_rank": pos.get(tid),
            "power_games": g,
            "win_pct_vs_similar": round(w[0] / w[1], 3) if w and w[1] else None,
            "power_rating": round(size_part + performance, 2),
            "power_performance": round(performance, 2),
            "power_basis": "size_and_results" if g else "size_only",
            "power_confidence": conf,
            "power_rating_pct": rating_to_pct(size_part + performance),
        }
    return out


FIELDS = ("power_score", "power_rank", "power_games", "win_pct_vs_similar",
          "power_rating", "power_performance", "power_basis", "power_confidence", "power_rating_pct")


def rating_to_pct(rating):
    """power_rating -> 0-100 (normal-curve percentile; same mapping for every state and both sports)."""
    return round(100 * 0.5 * (1 + math.erf((rating - PCT_MEAN) / (PCT_SPREAD * math.sqrt(2)))), 1)


def apply_power(final_path, gaps_path, folder, st, sport, season="2026-2027"):
    """Write the power fields into every team_total record (after win_pct). Returns (teams, teams_ranked)."""
    res = compute(gaps_path, folder, st, sport, season)
    look = ShareLookup(folder, st, sport, season)
    with open(final_path, encoding="utf-8") as f:
        recs = json.load(f)
    n = ranked = 0
    for i, r in enumerate(recs):
        if r.get("record_type") != "team_total":
            continue
        vals = res.get(r.get("team_id"))
        if vals is None:                                        # team in no game and not in the level store
            sh = look.get(r.get("team_id"))
            size_part = SIZE_POINTS_PER_SHARE * ((NEUTRAL_SHARE if sh is None else sh) - NEUTRAL_SHARE)
            vals = {"power_score": None, "power_rank": None, "power_games": 0, "win_pct_vs_similar": None,
                    "power_rating": round(size_part, 2), "power_performance": 0.0, "power_basis": "size_only",
                    "power_confidence": "low", "power_rating_pct": rating_to_pct(size_part)}
        if r.get("level_share") is not None and look.get(r.get("team_id")) is None:
            # a team of another state inside this file: its own record carries the size, use it
            rating = round(SIZE_POINTS_PER_SHARE * (r["level_share"] - NEUTRAL_SHARE) + vals["power_performance"], 2)
            vals = dict(vals, power_rating=rating, power_rating_pct=rating_to_pct(rating))
        out = {}
        for k, v in r.items():
            if k in FIELDS:
                continue
            out[k] = v
            if k == "win_pct":
                out.update(vals)
        for k, v in vals.items():
            out.setdefault(k, v)
        recs[i] = out
        n += 1
        ranked += 1 if vals["power_rank"] else 0
    tmp = final_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(recs, f, indent=4, ensure_ascii=False)
    os.replace(tmp, final_path)
    return n, ranked


# ---------------------------------------------------------------------------------------------------- two teams
def game_spread(games_a=0, games_b=0):
    """Spread (points) of the margin of a game between two teams; larger when a team has no completed game."""
    return math.sqrt(GAME_SPREAD ** 2 + UNRATED_VAR * ((games_a == 0) + (games_b == 0)))


def win_probability(rating_a, rating_b, games_a=0, games_b=0):
    """Chance (0-1) that team A beats team B: the rating difference is the expected margin, a game's margin is normal."""
    spread = game_spread(games_a, games_b)
    return 0.5 * (1 + math.erf((rating_a - rating_b) / (spread * math.sqrt(2))))


_RANK = {"low": 0, "medium": 1, "high": 2}


def compare(rec_a, rec_b):
    """Two team_total records of Final files (any states) -> chance of winning, edge wording and its basis."""
    ra, rb = rec_a.get("power_rating"), rec_b.get("power_rating")
    out = {"team_a": rec_a.get("team_name"), "team_b": rec_b.get("team_name"), "a_win_chance": None,
           "b_win_chance": None, "expected_margin_for_a": None, "edge": "", "basis": "", "confidence": "low",
           "sentence": ""}
    if ra is None or rb is None:
        out["sentence"] = "No power rating for at least one team."
        return out
    ga, gb = rec_a.get("power_games") or 0, rec_b.get("power_games") or 0
    p = win_probability(ra, rb, ga, gb)
    fav_a = p >= 0.5
    fav = max(p, 1 - p)
    conf = min((rec_a.get("power_confidence") or "low", rec_b.get("power_confidence") or "low"), key=_RANK.get)
    word = "Even matchup" if fav < 0.55 else "slight edge" if fav < 0.65 else "clear edge" if fav < 0.80 else "strong edge"
    both_size_only = rec_a.get("power_basis") == "size_only" and rec_b.get("power_basis") == "size_only"
    basis = "based on school size only" if both_size_only else f"school size plus {ga} and {gb} games"
    fav_name = out["team_a"] if fav_a else out["team_b"]
    out.update(a_win_chance=round(p, 3), b_win_chance=round(1 - p, 3), expected_margin_for_a=round(ra - rb, 1),
               edge=word, basis=basis, confidence=conf,
               sentence=(f"Even matchup ({basis}" if word == "Even matchup"
                         else f"{fav_name}: {word} (about {round(100 * fav)}%), {basis}")
               + (", low confidence)." if word == "Even matchup" and conf == "low" else
                  ")." if word == "Even matchup" else ", low confidence." if conf == "low" else "."))
    return out
