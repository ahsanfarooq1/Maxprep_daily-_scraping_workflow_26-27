"""level_rank.py - turn a team's level label into numbers that can be compared across states.

The client's rules (answers to the confirmation questions) are all kept in the tables below, so a later change is a
one-line edit here:
  * the ranking means SCHOOL SIZE: smallest level = weakest, largest = strongest
  * public levels: position in the state's own scale / number of levels = "share of scale" (level_share, 0-100)
  * Texas TAPPS (private) is treated as the public level of the same size (TAPPS 6A = 4A, 5A = 3A, 4A = 2A, 3A and below = 1A)
  * private schools elsewhere: all equal to each other and below every public level (rank 0, share 0)
  * group names with no size order (Southwest Prep, TCAF, Rural ...): tier "Other", no numbers
  * California: its divisions are playoff brackets that change every year -> tier "Not ranked", no numbers

rank_for() returns four fields that go into every Final record next to "level":
    level_tier        Public | Private | Other | Not ranked
    level_rank        position in the state's scale (1 = weakest), 0 for private, None otherwise
    level_scale_size  number of levels in the state's public scale (None when the state has none / not ranked)
    level_share       level_rank / level_scale_size * 100, one decimal (None when no rank)
"""

N = lambda k: [f"{i}A" for i in range(1, k + 1)]

# Public (state high-school association) scales, weakest -> strongest.
SCALES = {
    "AL": N(6), "AR": N(6), "AZ": N(6), "CO": N(6), "FL": N(6), "ID": N(6), "OR": N(6), "UT": N(6), "TX": N(6),
    "NV": N(5), "IL": N(4), "IN": N(4), "WY": N(4), "TN": N(4), "MS": N(7), "NC": N(8),
    "NM": ["A", "2A", "3A", "4A", "5A"],
    "GA": ["A", "AA", "AAA", "AAAA", "AAAAA", "AAAAAA", "AAAAAAA"],
    "WV": ["A", "AA", "AAA", "AAAA"],
    "OH": ["VII", "VI", "V", "IV", "III", "II", "I"],                   # I = largest
    "WA": ["1B", "2B", "1A", "2A", "3A", "4A"],
    "MI": ["4", "3", "2", "1"],                                         # Division 1 = largest
    "WI": ["5", "4", "3", "2", "1"],                                    # Division 1 = largest
    "MO": ["1", "2", "3", "4", "5", "6"],
    "VA": ["1", "2", "3", "4", "5", "6"],
    "KS": ["1A II", "1A I", "2A", "3A", "4A", "5A", "6A"],
    "LA": ["C", "B", "1A", "2A", "3A", "4A", "5A"],
    "OK": ["B-II", "B-I", "A", "2A", "3A", "4A", "5A", "6A"],
}

# Private / association leagues: a level (or league name) starting with one of these is private.
PRIVATE_PREFIXES = ("TAPPS", "AISA", "OCSAA", "GAPPS", "GCAA", "GIAA", "KCAA", "MAIS", "CAASC", "NCCSA", "NCISAA",
                    "VISAA", "II-")                                      # "II-A" / "II-AA" = Tennessee Division II

# Texas: TAPPS class -> the public class it is treated as (client's answer to question 4).
TAPPS_AS_PUBLIC = {"6A": "4A", "5A": "3A", "4A": "2A", "3A": "1A", "2A": "1A", "1A": "1A"}

NO_RANK = {"level_tier": "Other", "level_rank": None, "level_scale_size": None, "level_share": None}


def _is_private(label):
    u = (label or "").strip().upper()
    return any(u.startswith(p) for p in PRIVATE_PREFIXES)


def _public(state, level):
    scale = SCALES.get(state)
    if scale and level in scale:
        r = scale.index(level) + 1
        return r, len(scale)
    return None


def rank_for(state, level, level_source="", league=""):
    """-> dict(level_tier, level_rank, level_scale_size, level_share) for one team."""
    state = (state or "").upper()
    if state == "CA":
        return {"level_tier": "Not ranked", "level_rank": None, "level_scale_size": None, "level_share": None}
    if not level:
        return dict(NO_RANK)
    lv = str(level).strip()
    if state == "TX" and lv.upper().startswith("TAPPS"):
        cls = lv.upper().replace("TAPPS", "").strip().split()[0] if lv.upper().replace("TAPPS", "").strip() else ""
        pub = TAPPS_AS_PUBLIC.get(cls)
        if pub:
            r, n = _public("TX", pub)
            return {"level_tier": "Private", "level_rank": r, "level_scale_size": n, "level_share": round(100 * r / n, 1)}
    if _is_private(lv):
        scale = SCALES.get(state)
        return {"level_tier": "Private", "level_rank": 0, "level_scale_size": len(scale) if scale else None,
                "level_share": 0.0}
    if level_source != "league_name_text":                              # a bare league name is never a size level
        hit = _public(state, lv)
        if hit:
            r, n = hit
            return {"level_tier": "Public", "level_rank": r, "level_scale_size": n, "level_share": round(100 * r / n, 1)}
    return dict(NO_RANK)
