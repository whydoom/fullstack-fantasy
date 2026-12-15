"""Per-team weekly grid: every player the team rostered, by week.

For each week it needs two things:
  1. the full NFL player pool, to compute positional rank against everyone
     (not just rostered players) -- ESPN requires a sort alongside any limit
  2. the team's roster AS IT WAS that week, from the schedule's
     rosterForCurrentScoringPeriod, which carries lineupSlotId

Rows end up as the union of everyone who appeared on the roster in any week, so
a player shows a rank for every week he scored, with a status saying whether the
team had him and whether he started.

Raw pool responses are ~7MB each, so they are landed and reused.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from src.ingest.espn import (BASE, PROJECT_ROOT, EspnClient, current_season,
                             processed_dir)
from src.ingest.leagues import LEAGUES, keys, selected
from src.played import played

OUT_NAME = "espn_team_weeks.json"

ACTUAL, WEEKLY = 0, 1
BENCH_SLOTS = {20, 21}
POSITIONS = {1: "QB", 2: "RB", 3: "WR", 4: "TE", 5: "K", 16: "DST"}

# ESPN lineupSlotId -> label. Subtotals group by SLOT rather than by player
# position: a FLEX pick can be an RB, WR or TE, so attributing it back to a
# position would let a position's "actual" exceed its own "optimal" whenever
# the best lineup flexed a different position. Grouping by slot keeps every
# subtotal honest and makes them sum to the team total.
SLOT_LABEL = {0: "QB", 1: "TQB", 2: "RB", 3: "RB/WR", 4: "WR", 5: "WR/TE",
              6: "TE", 7: "OP", 16: "DST", 17: "K", 23: "FLEX"}

# order the subtotal bands follow, matching how the player rows are sorted
SLOT_ORDER = ["QB", "RB", "WR", "TE", "K", "DST", "FLEX"]


def fetch_pool(client, season, week):
    """Full player pool for one week, landed to disk and reused.

    The pool is league-scoped -- points are under that league's scoring and
    onTeamId is that league's owner -- so each league lands its own.
    """
    dest = client.raw_dir / str(season) / "player_pool" / f"week{week:02d}.json"
    if dest.exists():
        return json.loads(dest.read_text())

    headers = dict(client.session.headers)
    headers["X-Fantasy-Filter"] = json.dumps({"players": {
        "limit": 1500,
        "sortPercOwned": {"sortPriority": 1, "sortAsc": False},
    }})
    r = client.session.get(
        f"{BASE}/seasons/{season}/segments/0/leagues/{client.league_id}",
        params=[("view", "kona_player_info"), ("scoringPeriodId", week)],
        cookies=client.cookies, headers=headers, timeout=90,
    )
    r.raise_for_status()
    data = r.json()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(data))
    print(f"  landed pool week {week} ({len(r.content):,} bytes)")
    return data


def weekly_ranks(pool, week):
    """player_id -> (position, rank within position, points) for this week."""
    obj = pool[0] if isinstance(pool, list) and pool else pool
    rows = []
    for e in obj.get("players") or []:
        p = e.get("player") or {}
        wk = next((s for s in (p.get("stats") or [])
                   if s.get("scoringPeriodId") == week
                   and s.get("statSourceId") == ACTUAL
                   and s.get("statSplitTypeId") == WEEKLY), None)
        if not wk or wk.get("appliedTotal") is None:
            continue
        rows.append({
            "id": p.get("id"),
            "name": p.get("fullName"),
            "pos": POSITIONS.get(p.get("defaultPositionId"), "?"),
            "pts": round(wk["appliedTotal"], 2),
            # ESPN gives everyone a 0.0 total, even players who did not play; the
            # raw stat line tells them apart -- empty or all zeros means no game.
            "played": any(v for v in (wk.get("stats") or {}).values()),
        })

    out = {}
    for pos in {r["pos"] for r in rows}:
        group = sorted([r for r in rows if r["pos"] == pos],
                       key=lambda r: (-r["pts"], r["name"] or ""))
        for i, r in enumerate(group, 1):
            out[r["id"]] = {"pos": pos, "rank": i, "pts": r["pts"],
                            "name": r["name"], "played": r["played"]}
    return out


def season_ranks(pool, season):
    """player_id -> season-to-date positional rank and total points.

    ESPN carries the running season total in the same stats array, as
    scoringPeriodId 0 with the season split (statSplitTypeId 0).
    """
    obj = pool[0] if isinstance(pool, list) and pool else pool
    rows = []
    for e in obj.get("players") or []:
        p = e.get("player") or {}
        tot = next((s for s in (p.get("stats") or [])
                    if s.get("scoringPeriodId") == 0
                    and s.get("statSourceId") == ACTUAL
                    and s.get("statSplitTypeId") == 0
                    and s.get("seasonId") == season), None)
        if not tot or tot.get("appliedTotal") is None:
            continue
        rows.append({"id": p.get("id"),
                     "name": p.get("fullName"),
                     "pos": POSITIONS.get(p.get("defaultPositionId"), "?"),
                     "pts": round(tot["appliedTotal"], 2)})

    out = {}
    for pos in {r["pos"] for r in rows}:
        group = sorted([r for r in rows if r["pos"] == pos],
                       key=lambda r: (-r["pts"], r["name"] or ""))
        for i, r in enumerate(group, 1):
            out[r["id"]] = {"pos": pos, "rank": i, "pts": r["pts"]}
    return out


def weekly_rosters(client, season, week):
    """Per team for this week: each player's status, points and slot eligibility,
    plus the score ESPN recorded for the matchup.

    Eligibility is needed to work out the best lineup that was available; a
    player can only fill a slot his eligibleSlots list contains.
    """
    data = client.get(
        f"seasons/{season}/segments/0/leagues/{client.league_id}",
        params=[("view", "mBoxscore"), ("scoringPeriodId", week)],
    )
    obj = data[0] if isinstance(data, list) and data else data

    out = {}
    for game in obj.get("schedule") or []:
        if game.get("matchupPeriodId") != week:
            continue
        for side in ("home", "away"):
            s = game.get(side) or {}
            tid = s.get("teamId")
            entries = (s.get("rosterForCurrentScoringPeriod") or {}).get("entries") or []
            if not tid or not entries:
                continue

            players = {}
            for e in entries:
                p = (e.get("playerPoolEntry") or {}).get("player") or {}
                wk = next((x for x in (p.get("stats") or [])
                           if x.get("scoringPeriodId") == week
                           and x.get("statSourceId") == ACTUAL
                           and x.get("statSplitTypeId") == WEEKLY), None)
                players[e["playerId"]] = {
                    "status": ("start" if e.get("lineupSlotId") not in BENCH_SLOTS
                               else "bench"),
                    # which slot he actually filled, needed for per-slot subtotals
                    "slot": e.get("lineupSlotId"),
                    # a rostered player with no actuals scored nothing, which is
                    # different from "no data" -- he still occupied a roster spot
                    "pts": round((wk or {}).get("appliedTotal") or 0.0, 2),
                    "slots": p.get("eligibleSlots") or [],
                }
            out[tid] = {"players": players, "actual": round(s.get("totalPoints") or 0.0, 2)}
    return out


def lineup_slots(client, season):
    """Starting slots and how many of each, read from league settings."""
    data = client.get(
        f"seasons/{season}/segments/0/leagues/{client.league_id}",
        params=[("view", "mSettings")],
    )
    obj = data[0] if isinstance(data, list) and data else data
    counts = ((obj.get("settings") or {}).get("rosterSettings") or {}).get(
        "lineupSlotCounts") or {}
    return [(int(k), v) for k, v in counts.items()
            if v and int(k) not in BENCH_SLOTS]


def optimal_score(players, slots):
    """Best score the roster could have produced under the slot rules, exactly.

    An assignment problem (players to slots, each player once, each slot type up to
    its count), solved as a min-cost flow, so a player eligible in two groups (a
    WR who also plays CB, eligible at WR, FLEX and IDP) goes wherever the lineup
    gains most; a greedy fill can park him in the scarce slot and leave a better
    lineup unbuilt. Then, among the chosen players, a FLEX never holds someone who
    outscored a starter at a slot he could also fill: the best at each position sit
    in its own slots, the leftovers in the FLEX (the split the site's bands use).
    Ties go to the earlier slot in `slots` and the earlier player in `players`.
    """
    slots = [(sid, int(n)) for sid, n in slots if int(n) > 0]
    pids = list(players)
    P, S = len(pids), len(slots)
    src, sink = 0, P + S + 1
    graph = [[] for _ in range(P + S + 2)]

    def edge(a, b, cap, cost):
        graph[a].append([b, cap, cost, len(graph[b])])
        graph[b].append([a, 0, -cost, len(graph[a]) - 1])

    for i, pid in enumerate(pids):
        edge(src, 1 + i, 1, 0)
        for k, (sid, _) in enumerate(slots):
            if sid in players[pid]["slots"]:
                # cents, negated: a cheaper path is more points
                edge(1 + i, 1 + P + k, 1, -int(round(float(players[pid]["pts"] or 0.0) * 100)))
    for k, (_, n) in enumerate(slots):
        edge(1 + P + k, sink, n, 0)

    # successive shortest paths (Bellman-Ford; tiny graph) until every slot that can
    # be filled is: a min-cost max-flow, so, as before, no slot is left empty while
    # an eligible player sits (even one who scored below zero)
    while True:
        dist = [None] * len(graph)
        prev = [None] * len(graph)
        dist[src] = 0
        for _ in range(len(graph)):
            changed = False
            for a in range(len(graph)):
                if dist[a] is None:
                    continue
                for ei, (b, cap, cost, _) in enumerate(graph[a]):
                    if cap > 0 and (dist[b] is None or dist[a] + cost < dist[b]):
                        dist[b], prev[b] = dist[a] + cost, (a, ei)
                        changed = True
            if not changed:
                break
        if dist[sink] is None:
            break
        b = sink
        while b != src:
            a, ei = prev[b]
            graph[a][ei][1] -= 1
            rb = graph[a][ei][3]
            graph[b][rb][1] += 1
            b = a

    seat = {}
    for i, pid in enumerate(pids):
        for b, cap, cost, _ in graph[1 + i]:
            if 1 + P <= b <= P + S and cap == 0 and cost <= 0:
                seat[pid] = slots[b - 1 - P][0]

    # the best at a position in its own slot: swap a FLEX-type slot (one whose
    # eligible players span positions) with a narrower slot when that puts the
    # higher scorer in the narrower slot
    width = {sid: sum(1 for d in players.values() if sid in d["slots"]) for sid, _ in slots}
    pts = {pid: float(players[pid]["pts"] or 0.0) for pid in pids}
    changed = True
    while changed:
        changed = False
        for p in seat:
            for q in seat:
                sp, sq = seat[p], seat[q]
                if (sp != sq and width[sp] > width[sq] and pts[p] > pts[q]
                        and sq in players[p]["slots"] and sp in players[q]["slots"]):
                    seat[p], seat[q] = sq, sp
                    changed = True

    order = {sid: k for k, (sid, _) in enumerate(slots)}
    lineup = sorted(((seat[pid], pid, pts[pid]) for pid in pids if pid in seat),
                    key=lambda t: (order[t[0]], -t[2]))
    return round(sum(t[2] for t in lineup), 2), lineup


def team_directory(client, season):
    data = client.get(
        f"seasons/{season}/segments/0/leagues/{client.league_id}",
        params=[("view", "mTeam")],
    )
    obj = data[0] if isinstance(data, list) and data else data
    return {t["id"]: {"abbrev": t.get("abbrev") or f"T{t['id']}",
                      "name": t.get("name") or ""}
            for t in obj.get("teams") or []}


def latest_week(client, season):
    data = client.get(
        f"seasons/{season}/segments/0/leagues/{client.league_id}",
        params=[("view", "mRoster")],
    )
    obj = data[0] if isinstance(data, list) and data else data
    best = 0
    for t in obj.get("teams") or []:
        for e in (t.get("roster") or {}).get("entries", []) or []:
            p = (e.get("playerPoolEntry") or {}).get("player") or {}
            for s in p.get("stats") or []:
                if (s.get("statSourceId") == ACTUAL
                        and s.get("statSplitTypeId") == WEEKLY
                        and (s.get("appliedTotal") or 0) != 0):
                    best = max(best, s.get("scoringPeriodId") or 0)
    return best


def main(league_key):
    client = EspnClient(league_key)
    season = current_season()
    last = latest_week(client, season)
    weeks = list(range(1, last + 1))
    print(f"season {season}, weeks 1-{last}")

    teams = team_directory(client, season)
    slots = lineup_slots(client, season)
    print(f"starting slots: {slots}")

    ranks_by_week, rosters_by_week = {}, {}
    for wk in weeks:
        print(f"week {wk}:")
        ranks_by_week[wk] = weekly_ranks(fetch_pool(client, season, wk), wk)
        rosters_by_week[wk] = weekly_rosters(client, season, wk)
        print(f"  {len(ranks_by_week[wk])} ranked players, "
              f"{len(rosters_by_week[wk])} rosters")

    season_tot = season_ranks(fetch_pool(client, season, weeks[-1]), season)
    print(f"season-to-date ranks for {len(season_tot)} players")

    # actual vs best-available, per team per week
    scores = {}
    for tid in teams:
        per_week = {}
        for wk in weeks:
            entry = rosters_by_week[wk].get(tid)
            if not entry:
                continue
            opt, lineup = optimal_score(entry["players"], slots)
            actual = entry["actual"]

            act_slot, opt_slot = {}, {}
            for d in entry["players"].values():
                if d["status"] != "start" or d.get("slot") is None:
                    continue
                act_slot[d["slot"]] = act_slot.get(d["slot"], 0.0) + d["pts"]
            for slot_id, _pid, pts in lineup:
                opt_slot[slot_id] = opt_slot.get(slot_id, 0.0) + pts

            by_slot = {}
            for slot_id, _count in slots:
                label = SLOT_LABEL.get(slot_id, f"S{slot_id}")
                by_slot[label] = {
                    "actual": round(act_slot.get(slot_id, 0.0), 2),
                    "optimal": round(opt_slot.get(slot_id, 0.0), 2),
                }

            per_week[str(wk)] = {
                "actual": actual,
                "optimal": opt,
                "left": round(max(opt - actual, 0.0), 2),
                "by_slot": by_slot,
            }

        wk_keys = [k for k in per_week if k != "season"]
        labels = sorted({lbl for k in wk_keys for lbl in per_week[k]["by_slot"]},
                        key=lambda l: (SLOT_ORDER.index(l)
                                       if l in SLOT_ORDER else 99, l))
        per_week["season"] = {
            "actual": round(sum(per_week[k]["actual"] for k in wk_keys), 2),
            "optimal": round(sum(per_week[k]["optimal"] for k in wk_keys), 2),
            "left": round(sum(per_week[k]["left"] for k in wk_keys), 2),
            "by_slot": {
                lbl: {
                    "actual": round(sum(
                        per_week[k]["by_slot"].get(lbl, {}).get("actual", 0.0)
                        for k in wk_keys), 2),
                    "optimal": round(sum(
                        per_week[k]["by_slot"].get(lbl, {}).get("optimal", 0.0)
                        for k in wk_keys), 2),
                } for lbl in labels
            },
        }
        scores[tid] = per_week

    # Union of every player each team held at any point
    grid = {}
    for tid in teams:
        seen = {}
        for wk in weeks:
            entry = rosters_by_week[wk].get(tid) or {}
            for pid, d in (entry.get("players") or {}).items():
                seen.setdefault(pid, {})[wk] = d["status"]

        players = []
        for pid, statuses in seen.items():
            meta = next((ranks_by_week[w][pid] for w in weeks
                         if pid in ranks_by_week[w]), None)
            cells = {}
            for wk in weeks:
                r = ranks_by_week[wk].get(pid)
                cells[str(wk)] = {
                    "rank": r["rank"] if r else None,
                    "pts": r["pts"] if r else None,
                    "status": statuses.get(wk, "off"),
                    # no stat line at all is also "did not play"; nflverse's snaps
                    # and stats overrule ESPN's line where they can (src/played.py)
                    "played": played("espn", pid, season, wk, bool(r and r["played"])),
                }
            st = season_tot.get(pid)
            players.append({
                "id": pid,
                "name": (meta or {}).get("name") or f"player {pid}",
                "pos": (meta or {}).get("pos") or (st or {}).get("pos") or "?",
                "season": {"rank": (st or {}).get("rank"),
                           "pts": (st or {}).get("pts")},
                "weeks": cells,
            })

        order = {"QB": 0, "RB": 1, "WR": 2, "TE": 3, "K": 4, "DST": 5, "?": 9}
        players.sort(key=lambda p: (order.get(p["pos"], 9), p["name"]))
        grid[tid] = players
        gaps = {k: v for k, v in scores.get(tid, {}).items() if k != "season"}
        left = sum(v["left"] for v in gaps.values())
        print(f"  team {tid} ({teams[tid]['abbrev']}): {len(players)} players, "
              f"{left:.1f} pts left on the bench over {len(gaps)} weeks")

    OUT = processed_dir(league_key) / OUT_NAME
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({
        "league": league_key, "label": LEAGUES[league_key]["label"],
        "season": season, "weeks": weeks, "teams": teams,
        "slot_order": SLOT_ORDER,
        "grid": grid, "scores": scores,
    }, indent=2))
    print(f"\nwrote {OUT.relative_to(PROJECT_ROOT)}")


def cli(main):
    """Shared --league entry point: no flag runs every ESPN league in LEAGUES."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--league", choices=keys("espn"),
                    help="ESPN league key from src/ingest/leagues.py (default: all)")
    for key in selected(ap.parse_args().league, platform="espn"):
        print(f"\n=== {key} ===")
        main(key)


if __name__ == "__main__":
    cli(main)
