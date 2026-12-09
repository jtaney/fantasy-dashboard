#!/usr/bin/env python3
"""
Fantasy league dashboard builder (ESPN fantasy football, any number of leagues).

  python build_dashboard.py --sample   # build with made-up data, no ESPN needed
  python build_dashboard.py            # pull real data for the leagues in leagues.json
  add --password SECRET (or set DASH_PASSWORD in .env) to lock the page

Output: docs/index.html, one self-contained file (ready for GitHub Pages or sending as-is).

Real mode needs:  pip install espn-api cryptography
Private leagues also need ESPN_S2 and ESPN_SWID, set in a .env file or as environment variables.
Past seasons are cached in data/ and only fetched once. The current season is refetched on every run.
"""
import argparse
import base64
import datetime as dt
import json
import os
import pathlib
import random
import statistics
from collections import defaultdict

ROOT = pathlib.Path(__file__).resolve().parent
CACHE = ROOT / "data"
OUT = ROOT / "docs"
BENCH_SLOTS = {"BE", "IR"}


# ----------------------------------------------------------------------------- helpers
def load_env():
    p = ROOT / ".env"
    if p.exists():
        for line in p.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def nfl_season_year(today=None):
    today = today or dt.date.today()
    return today.year if today.month >= 8 else today.year - 1


# ----------------------------------------------------------------------------- ESPN fetch
def owner_of(team):
    """Stable manager id + display name. Managers are tracked by owner, since team names change."""
    owners = getattr(team, "owners", None)
    if owners:
        o = owners[0]
        if isinstance(o, dict):
            name = f"{o.get('firstName', '')} {o.get('lastName', '')}".strip() or o.get("displayName") or team.team_name
            return o.get("id") or name, name
        return str(o), str(o)
    o = getattr(team, "owner", None)
    if o:
        return str(o), str(o)
    return f"team{team.team_id}", team.team_name


def optimal_points(lineup):
    """Best possible starting lineup (greedy: fill the most restrictive slots first). Approximate."""
    slots = [p.slot_position for p in lineup if p.slot_position not in BENCH_SLOTS]

    def elig(p):
        return getattr(p, "eligibleSlots", None) or [p.position]

    players = sorted(lineup, key=lambda p: -(p.points or 0))
    used, total = set(), 0.0
    for s in sorted(slots, key=lambda s: sum(1 for p in lineup if s in elig(p))):
        for p in players:
            if id(p) not in used and s in elig(p):
                used.add(id(p))
                total += p.points or 0
                break
    return total


def fetch_season(league_id, year, s2, swid, season_year):
    from espn_api.football import League

    lg = League(league_id=league_id, year=year, espn_s2=s2, swid=swid)
    reg = lg.settings.reg_season_count
    tid2own, teams = {}, []
    for t in lg.teams:
        oid, oname = owner_of(t)
        tid2own[t.team_id] = oid
        teams.append(dict(owner_id=oid, owner=oname, team_name=t.team_name, wins=t.wins, losses=t.losses,
                          final_standing=getattr(t, "final_standing", 0) or 0))

    matchups, remaining = {}, {}
    for t in lg.teams:
        for i, opp in enumerate(t.schedule):
            if not hasattr(opp, "team_id"):
                continue  # bye
            week, key = i + 1, (i + 1, min(t.team_id, opp.team_id), max(t.team_id, opp.team_id))
            outcome = t.outcomes[i] if i < len(t.outcomes) else "U"
            if outcome in ("W", "L", "T"):
                matchups.setdefault(key, dict(week=week, a=tid2own[t.team_id], b=tid2own[opp.team_id],
                                              a_score=round(t.scores[i], 2), b_score=round(opp.scores[i], 2),
                                              playoff=week > reg))
            elif week <= reg:
                remaining.setdefault(key, [tid2own[t.team_id], tid2own[opp.team_id]])

    # Box scores (ESPN only serves these for 2019+): bench points and player season totals for draft ROI
    lineups, player_pts, player_pos = [], defaultdict(float), {}
    if year >= 2019 and matchups:
        for w in range(1, max(m["week"] for m in matchups.values()) + 1):
            try:
                boxes = lg.box_scores(w)
            except Exception as e:  # noqa: BLE001
                print(f"    box scores stopped at week {w}: {e}")
                break
            for b in boxes:
                for side in ("home", "away"):
                    team, lineup = getattr(b, f"{side}_team"), getattr(b, f"{side}_lineup")
                    if not hasattr(team, "team_id") or not lineup:
                        continue
                    actual = sum(p.points or 0 for p in lineup if p.slot_position not in BENCH_SLOTS)
                    lineups.append(dict(week=w, owner=tid2own[team.team_id], actual=round(actual, 2),
                                        optimal=round(max(actual, optimal_points(lineup)), 2)))
                    for p in lineup:
                        player_pts[p.playerId] += p.points or 0
                        if getattr(p, "position", None):
                            player_pos.setdefault(p.playerId, p.position)

    # NFL game logs for every drafted player: which weeks he actually played, rostered or not.
    # A week with stat details = played; a blank week = missed; no entry = bye.
    season_complete = year < season_year
    upto = None if season_complete else max(0, (getattr(lg, "nfl_week", 0) or 0) - 1)
    games = {}
    picks_raw = getattr(lg, "draft", None) or []
    # Before 2019 ESPN's weekly logs are unreliable (e.g. 2018 shows Le'Veon Bell playing 16 games in a year he sat out).
    ids = [pk.playerId for pk in picks_raw] if year >= 2019 else []
    for i in range(0, len(ids), 50):
        try:
            got = lg.player_info(playerId=ids[i:i + 50])
        except Exception as e:  # noqa: BLE001
            print(f"    game logs unavailable: {e}")
            break
        for pl in (got if isinstance(got, list) else [got]):
            weeks = {w: (bool((v or {}).get("breakdown")), (v or {}).get("points") or 0) for w, v in (pl.stats or {}).items()
                     if isinstance(w, int) and w > 0 and (upto is None or w <= upto)}
            games[pl.playerId] = weeks
    if games and not any(p for w in games.values() for p, _ in w.values()):
        games = {}  # ESPN keeps no game logs for this season

    def game_log(pid):
        weeks = games.get(pid)
        if weeks is None:
            return {}
        played = [w for w, (p, _) in weeks.items() if p]
        last = max(played) if played else 0
        missed = sorted(w for w, (p, _) in weeks.items() if w > last and not p)
        return dict(games=len(played), last_game=last, missed_after=len(missed), missed_weeks=missed,
                    season_pts=round(sum(pts for p, pts in weeks.values() if p), 1))

    draft = []
    for pk in picks_raw:
        own = tid2own.get(getattr(pk.team, "team_id", None))
        if own:
            pts = round(player_pts[pk.playerId], 1) if player_pts else None
            draft.append(dict(round=pk.round_num, pick=pk.round_pick, owner=own, player=pk.playerName, pts=pts,
                              pos=player_pos.get(pk.playerId), **game_log(pk.playerId)))

    complete = year < season_year or all(t["final_standing"] for t in teams)
    return dict(year=year, reg_weeks=reg, logs=bool(games), logs_upto=upto, playoff_teams=lg.settings.playoff_team_count, complete=complete,
                teams=teams, matchups=list(matchups.values()), remaining=list(remaining.values()),
                lineups=lineups, draft=draft)


def fetch_league(cfg, s2, swid):
    season_year = nfl_season_year()
    key = cfg.get("key") or str(cfg["league_id"])
    seasons = {}
    for year in range(cfg.get("first_year", season_year), season_year + 1):
        path = CACHE / f"{key}_{year}.json"
        if path.exists():
            cached = json.loads(path.read_text())
            stale = year >= 2019 and cached.get("draft") and ("pos" not in cached["draft"][0] or "logs" not in cached
                                                          or (cached.get("logs") and not any("season_pts" in d for d in cached["draft"])))
            if cached.get("complete") and not stale:
                seasons[str(year)] = cached
                continue
        print(f"  {cfg['name']} {year}: fetching…")
        try:
            data = fetch_season(cfg["league_id"], year, s2, swid, season_year)
        except Exception as e:  # noqa: BLE001
            print(f"    skipped ({e})")
            continue
        CACHE.mkdir(exist_ok=True)
        path.write_text(json.dumps(data))
        seasons[str(year)] = data
    return dict(key=key, name=cfg["name"], seasons=seasons, same_person=cfg.get("same_person", []))


# ----------------------------------------------------------------------------- sample data
FIRST = ["Mike", "Danny", "Chris", "Alex", "Ryan", "Kevin", "Sam", "Matt", "Nick", "Tony", "Greg", "Luis",
         "Priya", "Jordan", "Marcus", "Ben", "Owen", "Tara", "Devin", "Eli", "Hank", "Raj"]
TEAM_WORDS = ["Gronk Wild", "Mixon Messages", "Hurts Locker", "Kelce Grammer", "CeeDee Rom", "Bijan Mustard",
              "Waddle Waddle", "Purdy Good", "Lamb Chops", "London Calling", "Puka Shells", "Nacua Matata",
              "Tua Legit", "Chubb Club", "Kupp Cakes", "Saquon Dance", "Breece Lightning", "Jet Fuel",
              "Taco Tuesday", "Sauce Bosses", "Waiver Wire Wizards", "Bench Warmers"]
LAST = ["Marlowe", "Okafor", "Rivers", "Bennett", "Cole", "Delgado", "Hayes", "Ingram", "Jett", "Kingsley",
        "Lyle", "Monroe", "Nash", "Pryor", "Quill", "Royce", "Stroud", "Tate", "Vance", "Wilder"]
POS = ["QB", "RB", "RB", "WR", "WR", "WR", "TE"]


def round_robin(teams):
    t = teams[:] + ([None] if len(teams) % 2 else [])
    n, rounds = len(t), []
    for _ in range(n - 1):
        rounds.append([(t[i], t[n - 1 - i]) for i in range(n // 2) if None not in (t[i], t[n - 1 - i])])
        t = [t[0], t[-1]] + t[1:-1]
    return rounds


def sample_league(key, name, owners, first, last, reg, P, rnd):
    skill = {o: rnd.gauss(0, 7) for o in owners}
    tname = {o: rnd.choice(TEAM_WORDS) for o in owners}
    seasons = {}
    for yr in range(first, last + 1):
        for o in owners:
            skill[o] = 0.6 * skill[o] + rnd.gauss(0, 5)
            if rnd.random() < 0.3:
                tname[o] = rnd.choice(TEAM_WORDS)
        complete = yr < last
        done = reg if complete else reg - 1
        order = owners[:]
        rnd.shuffle(order)
        rr = round_robin(order)
        rec, pf, matchups, lineups = {o: 0 for o in owners}, {o: 0.0 for o in owners}, [], []

        def score(o):
            return round(max(48, rnd.gauss(112 + skill[o], 23)), 2)

        def play(a, b, week, playoff):
            sa, sb = score(a), score(b)
            matchups.append(dict(week=week, a=a, b=b, a_score=sa, b_score=sb, playoff=playoff))
            if not playoff:
                for o, s in ((a, sa), (b, sb)):
                    lineups.append(dict(week=week, owner=o, actual=s, optimal=round(s + rnd.expovariate(1 / 9), 2)))
                pf[a] += sa
                pf[b] += sb
                rec[a if sa > sb else b] += 1
            return (a, b) if sa >= sb else (b, a)

        for w in range(1, done + 1):
            for a, b in rr[(w - 1) % len(rr)]:
                play(a, b, w, False)
        remaining = [[a, b] for w in range(done + 1, reg + 1) for a, b in rr[(w - 1) % len(rr)]]

        finish = {}
        if complete:
            s = sorted(owners, key=lambda o: (-rec[o], -pf[o]))
            wk = reg + 1
            if P == 6:
                wa, la = play(s[2], s[5], wk, True)
                wb, lb = play(s[3], s[4], wk, True)
                lo, hi = sorted([wa, wb], key=s.index)[::-1]
                wk += 1
                tail = sorted([la, lb], key=s.index)
            else:
                lo, hi, tail = s[3], s[2], []
            w1, l1 = play(s[0], lo, wk, True)
            w2, l2 = play(s[1], hi, wk, True)
            champ, runner = play(w1, w2, wk + 1, True)
            third, fourth = play(l1, l2, wk + 1, True)
            ordered = [champ, runner, third, fourth] + tail
            ordered += [o for o in s if o not in ordered]
            finish = {o: i + 1 for i, o in enumerate(ordered)}

        draft, n = [], len(owners)
        for r in range(1, 16):
            for i, o in enumerate(order if r % 2 else order[::-1]):
                pts = round(max(4, rnd.gauss(255 - 12 * r, 65)), 1)
                pos = rnd.choice(POS)
                draft.append(dict(round=r, pick=i + 1, owner=o, pts=pts, pos=pos,
                                  player=f"{rnd.choice('ABCDEJKLMRST')}. {rnd.choice(LAST)}"))
        seasons[str(yr)] = dict(year=yr, reg_weeks=reg, playoff_teams=P, complete=complete,
                                teams=[dict(owner_id=o, owner=o, team_name=tname[o], wins=rec[o],
                                            final_standing=finish.get(o, 0)) for o in owners],
                                matchups=matchups, remaining=remaining, lineups=lineups, draft=draft)
    return dict(key=key, name=name, seasons=seasons)


def sample_leagues():
    rnd = random.Random(42)
    a = rnd.sample(FIRST, 10)
    b = rnd.sample(FIRST, 12)
    last = nfl_season_year()
    return [sample_league("main", "Sunday Scaries League", a, last - 7, last, 14, 4, rnd),
            sample_league("work", "Office League", b, last - 4, last, 14, 6, rnd)]


# ----------------------------------------------------------------------------- analytics
def merge_accounts(seasons, years, same_person=()):
    """One person can own several ESPN accounts over the years. Treat accounts with the same
    manager name (ignoring capitals and spaces) as one manager, keyed by their newest account.
    same_person (from leagues.json) lists groups of different names that are one person."""
    base = lambda n: " ".join(str(n).lower().split())  # noqa: E731
    alias = {base(n): base(g[-1]) for g in same_person for n in g}
    norm = lambda n: alias.get(base(n), base(n))  # noqa: E731
    newest = {}
    for y in years:
        for t in seasons[y]["teams"]:
            newest[norm(t["owner"])] = t["owner_id"]
    canon = {}
    for y in years:
        for t in seasons[y]["teams"]:
            canon[t["owner_id"]] = newest[norm(t["owner"])]
    if all(k == v for k, v in canon.items()):
        return seasons
    c = lambda o: canon.get(o, o)  # noqa: E731
    out = {}
    for y in years:
        S = dict(seasons[y])
        S["teams"] = [dict(t, owner_id=c(t["owner_id"])) for t in S["teams"]]
        S["matchups"] = [dict(m, a=c(m["a"]), b=c(m["b"])) for m in S.get("matchups", [])]
        S["lineups"] = [dict(l, owner=c(l["owner"])) for l in S.get("lineups", [])]
        if "draft" in S:
            S["draft"] = [dict(d, owner=c(d["owner"])) for d in S["draft"]]
        S["remaining"] = [[c(a), c(b)] for a, b in S.get("remaining", [])]
        out[y] = S
    return out


def compute(lg):
    years = sorted(lg["seasons"], key=int)
    seasons = merge_accounts(lg["seasons"], years, lg.get("same_person", []))
    names = {}
    for y in years:
        for t in seasons[y]["teams"]:
            names[t["owner_id"]] = t["owner"]
    N = lambda o: names.get(o, str(o))  # noqa: E731

    st = defaultdict(lambda: dict(seasons=0, w=0, l=0, t=0, pf=0.0, games=0, titles=0, finishes=[],
                                  exp=0.0, act=0.0, playoffs=0, ap=[0, 0, 0]))
    h2h = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    rec = dict(high=None, low=None, blowout=None, closest=None)
    luck_seasons, champions = [], []
    bench_tot, bench_wks, bench_worst = defaultdict(float), defaultdict(int), []
    picks = []

    def allplay(reg):
        weeks = defaultdict(list)
        for m in reg:
            ra = 1 if m["a_score"] > m["b_score"] else 0.5 if m["a_score"] == m["b_score"] else 0
            weeks[m["week"]] += [(m["a"], m["a_score"], ra), (m["b"], m["b_score"], 1 - ra)]
        exp, act = defaultdict(float), defaultdict(float)
        rec = defaultdict(lambda: [0, 0, 0])  # raw all-play wins, losses, ties against every other team
        for rows in weeks.values():
            for o, s, r in rows:
                beat = sum((s2 < s) + 0.5 * (s2 == s) for o2, s2, _ in rows if o2 != o)
                exp[o] += beat / max(1, len(rows) - 1)
                act[o] += r
                for o2, s2, _ in rows:
                    if o2 != o:
                        rec[o][0 if s > s2 else 1 if s < s2 else 2] += 1
        return exp, act, len(weeks), rec

    for y in years:
        S = seasons[y]
        P = S.get("playoff_teams", 4)
        for t in S["teams"]:
            o = t["owner_id"]
            st[o]["seasons"] += 1
            st[o]["last_year"] = int(y)
            fs = t.get("final_standing") or 0
            if S["complete"] and fs:
                st[o]["finishes"].append(fs)
                st[o]["playoffs"] += fs <= P
                if fs == 1:
                    st[o]["titles"] += 1
                    champions.append(dict(year=int(y), owner=N(o), team=t["team_name"]))
        for m in S["matchups"]:
            a, b, sa, sb = m["a"], m["b"], m["a_score"], m["b_score"]
            w_, l_ = (a, b) if sa >= sb else (b, a)
            if sa != sb:
                h2h[w_][l_][0] += 1
                h2h[l_][w_][1] += 1
            for o, s, opp in ((a, sa, b), (b, sb, a)):
                e = dict(owner=N(o), score=s, opp=N(opp), year=int(y), week=m["week"])
                if not rec["high"] or s > rec["high"]["score"]:
                    rec["high"] = e
                if s > 0 and (not rec["low"] or s < rec["low"]["score"]):
                    rec["low"] = e
            margin = round(abs(sa - sb), 2)
            e = dict(winner=N(w_), loser=N(l_), margin=margin, year=int(y), week=m["week"],
                     score=f"{max(sa, sb):.2f}–{min(sa, sb):.2f}", playoff=m["playoff"])
            if not rec["blowout"] or margin > rec["blowout"]["margin"]:
                rec["blowout"] = e
            if not rec["closest"] or margin < rec["closest"]["margin"]:
                rec["closest"] = e
        reg = [m for m in S["matchups"] if not m["playoff"]]
        for m in reg:
            for o, s, os_ in ((m["a"], m["a_score"], m["b_score"]), (m["b"], m["b_score"], m["a_score"])):
                st[o]["games"] += 1
                st[o]["pf"] += s
                st[o]["w" if s > os_ else "l" if s < os_ else "t"] += 1
        exp, act, _, aprec = allplay(reg)
        for o in exp:
            st[o]["exp"] += exp[o]
            for i in range(3):
                st[o]["ap"][i] += aprec[o][i]
            st[o]["act"] += act[o]
            luck_seasons.append(dict(owner=N(o), year=int(y), luck=round(act[o] - exp[o], 2),
                                     wins=act[o], exp=round(exp[o], 1)))
        for l in S.get("lineups", []):
            left = max(0.0, l["optimal"] - l["actual"])
            bench_tot[l["owner"]] += left
            bench_wks[l["owner"]] += 1
            bench_worst.append(dict(owner=N(l["owner"]), left=round(left, 2), year=int(y), week=l["week"],
                                    actual=l["actual"], optimal=l["optimal"]))
        dp = [d for d in S.get("draft", []) if d.get("pts") is not None]
        if dp and S["complete"]:
            by_round = defaultdict(list)
            for d in dp:
                by_round[d["round"]].append(d["pts"])
            for d in dp:
                picks.append(dict(owner=N(d["owner"]), player=d["player"], round=d["round"], pick=d["pick"],
                                  year=int(y), pts=d["pts"], pos=d.get("pos"),
                                  base=statistics.mean(by_round[d["round"]])))

    latest_owners = {t["owner_id"] for t in seasons[max(years, key=int)]["teams"]}
    table = []
    for o, s in st.items():
        g = s["w"] + s["l"] + s["t"]
        table.append(dict(owner=N(o), seasons=s["seasons"], w=s["w"], l=s["l"], t=s["t"],
                          pct=round((s["w"] + 0.5 * s["t"]) / g, 3) if g else 0,
                          ppg=round(s["pf"] / s["games"], 1) if s["games"] else 0, titles=s["titles"],
                          playoffs=s["playoffs"],
                          avg_finish=round(statistics.mean(s["finishes"]), 1) if s["finishes"] else None,
                          luck=round(s["act"] - s["exp"], 1),
                          ap_w=s["ap"][0], ap_l=s["ap"][1], ap_t=s["ap"][2],
                          ap_pct=round((s["ap"][0] + 0.5 * s["ap"][2]) / sum(s["ap"]), 3) if sum(s["ap"]) else 0,
                          active=o in latest_owners, last_year=s.get("last_year")))
    table.sort(key=lambda r: (-r["titles"], -r["pct"]))

    owners = [r["owner"] for r in table]
    inv = {N(o): o for o in st}
    matrix = [[h2h[inv[a]][inv[b]] if a != b else None for b in owners] for a in owners]

    bench = None
    if bench_wks:
        bench = dict(by_owner=sorted([dict(owner=N(o), total=round(bench_tot[o], 1),
                                           per_week=round(bench_tot[o] / bench_wks[o], 1)) for o in bench_wks],
                                     key=lambda r: -r["per_week"]),
                     worst=sorted(bench_worst, key=lambda r: -r["left"])[:5])
    # Fair comparison: measure each pick against picks of the SAME POSITION taken in the same round,
    # pooled across every season. If fewer than 5 others exist, widen to neighbouring rounds until there are.
    by_pos_round = defaultdict(list)
    for i, p in enumerate(picks):
        if p["pos"]:
            by_pos_round[(p["pos"], p["round"])].append((i, p["pts"]))
    max_round = max((p["round"] for p in picks), default=0)
    for i, p in enumerate(picks):
        if not p["pos"]:
            p["delta"], p["vs"] = round(p["pts"] - p.pop("base"), 1), "all"
            continue
        p.pop("base")
        for w in range(0, max_round + 1):
            pool = [pts for r in range(p["round"] - w, p["round"] + w + 1)
                    for j, pts in by_pos_round.get((p["pos"], r), []) if j != i]
            if len(pool) >= 5 or w == max_round:
                break
        p["delta"] = round(p["pts"] - statistics.mean(pool), 1) if pool else 0.0
        p["vs"] = f"Rd {p['round']}" if w == 0 else f"Rd {max(1, p['round'] - w)}–{p['round'] + w}"
        p["vs_n"] = len(pool)

    draft = None
    if picks:
        dg = defaultdict(list)
        for p in picks:
            dg[p["owner"]].append(p["delta"])
        steals_all = sorted([p for p in picks if p["round"] >= 3], key=lambda p: -p["delta"])
        keep_ids = {id(p) for p in steals_all[:150]}
        per_pos = defaultdict(int)
        for p in steals_all:  # also keep the top 60 of each position so position filters stay full
            if p["pos"] and per_pos[p["pos"]] < 60:
                per_pos[p["pos"]] += 1
                keep_ids.add(id(p))
        draft = dict(steals=[p for p in steals_all if id(p) in keep_ids],
                     busts=sorted([p for p in picks if p["round"] <= 2], key=lambda p: p["delta"]),
                     by_owner=sorted([dict(owner=k, avg=round(statistics.mean(v), 1)) for k, v in dg.items()],
                                     key=lambda r: -r["avg"]))

    # ---- season-ending absences: drafted players who stopped playing with 4+ games left and never returned.
    # Each one is weighted by draft round and timing: a round's value is what picks from that round typically score
    # per game in this league, above what the last 3 rounds score (about waiver level); values never rise with later
    # rounds. Cost = round value x fantasy weeks missed.
    injuries = None
    log_years = [y for y in years if seasons[y].get("logs")]
    if log_years:
        by_r = defaultdict(list)
        for y in log_years:
            for d in seasons[y].get("draft", []):
                if d.get("pos") != "D/ST" and d.get("games"):
                    by_r[d["round"]].append(d["season_pts"] / d["games"])
        rounds_ = sorted(by_r)
        late = [x for r in rounds_[-3:] for x in by_r[r]]
        base = statistics.mean(late) if late else 0
        round_value, prev = {}, None
        for r in rounds_:
            v = max(0.5, statistics.mean(by_r[r]) - base)
            prev = v if prev is None else min(prev, v)
            round_value[r] = round(prev, 2)

        den, lost = defaultdict(int), []
        for y in log_years:
            S = seasons[y]
            last_fwk = max((m["week"] for m in S["matchups"]), default=0)
            if not S["complete"] and S.get("logs_upto"):
                last_fwk = min(max(last_fwk, S["logs_upto"]), S["logs_upto"])
            for d in S.get("draft", []):
                if d.get("pos") == "D/ST" or "missed_after" not in d:
                    continue
                pos = d.get("pos") or "?"
                den[f"{y}|{d['round']}|{pos}|{N(d['owner'])}"] += 1
                if d["missed_after"] >= 4:
                    fwm = sum(1 for w in d.get("missed_weeks", []) if w <= last_fwk)
                    ppg = round_value.get(d["round"], 0.5)
                    lost.append(dict(year=int(y), round=d["round"], pick=d["pick"], owner=N(d["owner"]), player=d["player"],
                                     pos=pos, last=d["last_game"], games=d["games"], missed=d["missed_after"],
                                     fwm=fwm, ppg=round(ppg, 1), cost=round(ppg * fwm, 1),
                                     current=not S["complete"]))
        injuries = dict(years=[int(y) for y in log_years], current=int(years[-1]) if not seasons[years[-1]]["complete"] else None,
                        upto=seasons[years[-1]].get("logs_upto"), den=den,
                        round_value=round_value, base_ppg=round(base, 1),
                        lost=sorted(lost, key=lambda r: (r["round"], r["year"], r["pick"])))

    # ---- awards: per season and all-time (everyone, past and present)
    def top2(d, hi=True, key=lambda v: v):
        return sorted(d.items(), key=lambda kv: key(kv[1]), reverse=hi)

    nm = lambda o: N(o) if o in names else o  # noqa: E731

    def award(k, ranked, fmt_v, detail=lambda o, v: ""):
        """Winner(s) and runner-up; exact ties share the award."""
        if not ranked:
            return None
        best = ranked[0][1]
        tied = [o for o, v in ranked if v == best]
        rest = [(o, v) for o, v in ranked if v != best]
        return dict(key=k, winner=" & ".join(nm(o) for o in tied), tie=len(tied) > 1, value=fmt_v(best), detail=detail(ranked[0][0], best),
                    runner=nm(rest[0][0]) if rest else None, runner_value=fmt_v(rest[0][1]) if rest else None)

    inj_lost = (injuries or {}).get("lost", [])
    by_season, AT = {}, defaultdict(lambda: defaultdict(float))
    at_scores, at_low, at_games = defaultdict(list), [], defaultdict(int)
    for y in years:
        S = seasons[y]
        reg = [m for m in S["matchups"] if not m["playoff"]]
        if not reg:
            continue
        exp, act, _, _ = allplay(reg)
        scores, pa, close_l, highs = defaultdict(list), defaultdict(float), defaultdict(int), defaultdict(int)
        weeks = defaultdict(list)
        for m in reg:
            for o, sc, os_ in ((m["a"], m["a_score"], m["b_score"]), (m["b"], m["b_score"], m["a_score"])):
                scores[o].append(sc); pa[o] += os_; weeks[m["week"]].append((o, sc))
                if sc < os_ and os_ - sc < 5:
                    close_l[o] += 1
                if sc > 0:
                    at_low.append((o, sc, int(y), m["week"]))
        for w, rows in weeks.items():
            hi = max(sc for _, sc in rows)
            for o, sc in rows:
                if sc == hi:
                    highs[o] += 1
        luck = {o: act[o] - exp[o] for o in exp}
        sd = {o: statistics.pstdev(v) for o, v in scores.items() if len(v) >= 3}
        lows = {}
        for o, v in scores.items():
            nz = [x for x in v if x > 0]
            if nz:
                lows[o] = min(nz)
        fin = {t["owner_id"]: t.get("final_standing") or 0 for t in S["teams"]}
        if S["complete"] and any(fin.values()):
            worst = max(fin.values())
            last = {o: f for o, f in fin.items() if f == worst}
            toilet = [(o, "last place") for o in last] + [(o, f"{f}th") for o, f in sorted(fin.items(), key=lambda kv: -kv[1]) if o not in last][:1]
        else:
            wl = defaultdict(float)
            for m in reg:
                if m["a_score"] > m["b_score"]: wl[m["a"]] += 1
                elif m["b_score"] > m["a_score"]: wl[m["b"]] += 1
                else: wl[m["a"]] += .5; wl[m["b"]] += .5
            order = sorted(scores, key=lambda o: (wl[o], sum(scores[o])))
            toilet = [(o, f"{wl[o]:g}-{len(scores[o]) - wl[o]:g} so far") for o in order[:2]]
        wk_bench = defaultdict(float)
        for l in S.get("lineups", []):
            wk_bench[l["owner"]] += max(0.0, l["optimal"] - l["actual"])
        yp = [p for p in picks if p["year"] == int(y)]
        steal = sorted([p for p in yp if p["round"] >= 3], key=lambda p: -p["delta"])[:2]
        bust = sorted([p for p in yp if p["round"] <= 2], key=lambda p: p["delta"])[:2]
        yinj = defaultdict(float)
        for x in inj_lost:
            if x["year"] == int(y):
                yinj[x["owner"]] += x["cost"]
        A_ = [
            dict(key="toilet", winner=N(toilet[0][0]), value=toilet[0][1], detail="",
                 runner=N(toilet[1][0]) if len(toilet) > 1 else None, runner_value=toilet[1][1] if len(toilet) > 1 else None),
            award("horseshoe", top2(luck), lambda v: f"+{v:.1f} wins"),
            award("robbed", top2(luck, hi=False), lambda v: f"{v:.1f} wins"),
            award("bench", top2(wk_bench), lambda v: f"{v:,.0f} pts") if wk_bench else None,
            award("heartbreak", top2(close_l), lambda v: f"{v:g} losses") if close_l else None,
            award("punching", top2(pa), lambda v: f"{v:,.0f} pts against"),
            award("coaster", top2(sd), lambda v: f"±{v:.1f} pts a week"),
            award("icecold", top2(lows, hi=False), lambda v: f"{v:.1f} pts"),
            award("baller", top2(highs), lambda v: f"{v:g} weekly highs") if highs else None,
            dict(key="galaxy", winner=steal[0]["owner"], value=f"{steal[0]['delta']:+.0f} pts", detail=f"{steal[0]['player']} · Rd {steal[0]['round']}",
                 runner=steal[1]["owner"] if len(steal) > 1 else None, runner_value=f"{steal[1]['player']} {steal[1]['delta']:+.0f}" if len(steal) > 1 else None) if steal else None,
            dict(key="wasted", winner=bust[0]["owner"], value=f"{bust[0]['delta']:+.0f} pts", detail=f"{bust[0]['player']} · Rd {bust[0]['round']}",
                 runner=bust[1]["owner"] if len(bust) > 1 else None, runner_value=f"{bust[1]['player']} {bust[1]['delta']:+.0f}" if len(bust) > 1 else None) if bust else None,
            award("er", top2(yinj), lambda v: f"−{v:.0f} pts to injuries") if yinj else None,
        ]
        by_season[y] = dict(complete=S["complete"], awards=[x for x in A_ if x])
        # all-time tallies
        if S["complete"]:
            for o in [o for o, _ in toilet if _ == "last place"]:
                AT["toilet"][o] += 1
        for o, v in close_l.items(): AT["heartbreak"][o] += v
        for o, v in highs.items(): AT["baller"][o] += v
        for o, v in scores.items():
            at_scores[o] += v; at_games[o] += len(v); AT["pa"][o] += pa[o]
    # All-time awards only consider current members (by account id or by name); season awards include everyone.
    act_names = {N(o) for o in latest_owners}
    is_act = lambda o: o in latest_owners or o in act_names  # noqa: E731
    pa_pg = {o: AT["pa"][o] / at_games[o] for o in at_games if at_games[o] >= 28 and is_act(o)}
    avg_fin = {r["owner"]: r["avg_finish"] or 0 for r in table}
    sd_all = {o: statistics.pstdev(v) for o, v in at_scores.items() if len(v) >= 28 and is_act(o)}
    luck_all = {r["owner"]: r["luck"] for r in table if is_act(r["owner"])}
    bench_pw = {r["owner"]: r["per_week"] for r in (bench["by_owner"] if bench else []) if is_act(r["owner"])}
    inj_seasons = defaultdict(set)
    for k in (injuries or {}).get("den", {}):
        yy, _, _, oo = k.split("|"); inj_seasons[oo].add(yy)
    inj_tot = defaultdict(float)
    for x in inj_lost: inj_tot[x["owner"]] += x["cost"]
    inj_ps = {o: inj_tot[o] / len(inj_seasons[o]) for o in inj_seasons if len(inj_seasons[o]) >= 3 and is_act(o)}
    low_sorted = sorted([r for r in at_low if is_act(r[0])], key=lambda r: r[1])[:2]
    all_steals = sorted([p for p in picks if p["round"] >= 3 and is_act(p["owner"])], key=lambda p: -p["delta"])[:2]
    all_busts = sorted([p for p in picks if p["round"] <= 2 and is_act(p["owner"])], key=lambda p: p["delta"])[:2]
    toilet_act = {o: AT["toilet"].get(o, 0) for o in latest_owners}
    AL = [
        (lambda r: dict(r, winner=r["winner"].split(" & ")[0], tie=False,
                        runner=r["winner"].split(" & ")[1] if " & " in r["winner"] else r["runner"],
                        runner_value=r["value"] if " & " in r["winner"] else r["runner_value"])
         if r else None)(award("toilet", sorted(((o, v) for o, v in toilet_act.items()),
                                                key=lambda kv: (kv[1], avg_fin.get(nm(kv[0]), 0)), reverse=True),
                               lambda v: f"{v:g}× last place")) if toilet_act else None,
        award("horseshoe", top2(luck_all), lambda v: f"{v:+.1f} wins career"),
        award("robbed", top2(luck_all, hi=False), lambda v: f"{v:+.1f} wins career"),
        award("bench", top2(bench_pw), lambda v: f"{v:.1f} pts a week") if bench_pw else None,
        award("heartbreak", top2({o: v for o, v in AT["heartbreak"].items() if is_act(o)}), lambda v: f"{v:g} close losses"),
        award("punching", top2(pa_pg), lambda v: f"{v:.1f} pts against per game"),
        award("coaster", top2(sd_all), lambda v: f"±{v:.1f} pts a week"),
        dict(key="icecold", winner=N(low_sorted[0][0]), value=f"{low_sorted[0][1]:.1f} pts", detail=f"{low_sorted[0][2]} · week {low_sorted[0][3]}",
             runner=N(low_sorted[1][0]) if len(low_sorted) > 1 else None, runner_value=f"{low_sorted[1][1]:.1f} ({low_sorted[1][2]})" if len(low_sorted) > 1 else None) if low_sorted else None,
        award("baller", top2({o: v for o, v in AT["baller"].items() if is_act(o)}), lambda v: f"{v:g} weekly highs"),
        dict(key="galaxy", winner=all_steals[0]["owner"], value=f"{all_steals[0]['delta']:+.0f} pts", detail=f"{all_steals[0]['player']} · Rd {all_steals[0]['round']} · {all_steals[0]['year']}",
             runner=all_steals[1]["owner"] if len(all_steals) > 1 else None, runner_value=f"{all_steals[1]['player']} {all_steals[1]['delta']:+.0f}" if len(all_steals) > 1 else None) if all_steals else None,
        dict(key="wasted", winner=all_busts[0]["owner"], value=f"{all_busts[0]['delta']:+.0f} pts", detail=f"{all_busts[0]['player']} · Rd {all_busts[0]['round']} · {all_busts[0]['year']}",
             runner=all_busts[1]["owner"] if len(all_busts) > 1 else None, runner_value=f"{all_busts[1]['player']} {all_busts[1]['delta']:+.0f}" if len(all_busts) > 1 else None) if all_busts else None,
        award("er", top2(inj_ps), lambda v: f"−{v:.0f} pts a season") if inj_ps else None,
    ]
    awards = dict(alltime=[x for x in AL if x], seasons={y: by_season[y] for y in by_season})

    # ---- individual histories (active managers only)
    latest = seasons[years[-1]]
    active_ids = {t["owner_id"] for t in latest["teams"]}
    games_by = defaultdict(list)
    seasons_by = defaultdict(list)
    for y in years:
        S = seasons[y]
        P = S.get("playoff_teams", 4)
        fin = {t["owner_id"]: t.get("final_standing") or 0 for t in S["teams"]}
        made = {o for o, f in fin.items() if S["complete"] and f and f <= P}
        reg = [m for m in S["matchups"] if not m["playoff"]]
        exp, act, nweeks, aprec = allplay(reg)
        pf, pa, wl = defaultdict(float), defaultdict(float), defaultdict(lambda: [0, 0, 0])
        for m in sorted(S["matchups"], key=lambda m: m["week"]):
            for o, sc, op, osc in ((m["a"], m["a_score"], m["b"], m["b_score"]), (m["b"], m["b_score"], m["a"], m["a_score"])):
                if not m["playoff"]:
                    pf[o] += sc; pa[o] += osc
                    wl[o][0 if sc > osc else 1 if sc < osc else 2] += 1
                if o in active_ids and (not m["playoff"] or (o in made and op in made)):
                    games_by[o].append(dict(y=int(y), w=m["week"], opp=N(op), s=sc, os=osc, po=m["playoff"]))
        pf_rank = {o: i + 1 for i, o in enumerate(sorted(pf, key=lambda o: -pf[o]))}
        for t in S["teams"]:
            o = t["owner_id"]
            if o not in active_ids:
                continue
            g = sum(aprec[o])
            seasons_by[o].append(dict(year=int(y), team=t["team_name"], w=wl[o][0], l=wl[o][1], t=wl[o][2],
                                      pf=round(pf[o], 1), pa=round(pa[o], 1), pf_rank=pf_rank.get(o), teams=len(S["teams"]),
                                      ap=round((aprec[o][0] + 0.5 * aprec[o][2]) / g, 3) if g else None,
                                      luck=round(act[o] - exp[o], 1), finish=fin[o] if S["complete"] else None,
                                      playoffs=o in made, champ=S["complete"] and fin[o] == 1, complete=S["complete"]))

    def streak(gs, want):
        best, cur, start, bs = 0, 0, None, None
        for g in gs:
            r = "W" if g["s"] > g["os"] else "L" if g["s"] < g["os"] else "T"
            if r == want:
                cur += 1
                start = start or g
                if cur > best:
                    best, bs = cur, (start, g)
            else:
                cur, start = 0, None
        if not bs:
            return None
        return dict(n=best, frm=f"{bs[0]['y']} wk {bs[0]['w']}", to=f"{bs[1]['y']} wk {bs[1]['w']}")

    individuals = []
    for o in active_ids:
        gs = sorted(games_by[o], key=lambda g: (g["y"], g["w"]))
        reg_g = [g for g in gs if not g["po"]]
        po_g = [g for g in gs if g["po"]]
        close = [g for g in reg_g if abs(g["s"] - g["os"]) < 5 and g["s"] != g["os"]]
        top = lambda key, rev=True, pool=gs: (sorted(pool, key=key, reverse=rev) or [None])[0]  # noqa: E731
        g_ = lambda g: g and dict(score=g["s"], opp_score=g["os"], opp=g["opp"], year=g["y"], week=g["w"], playoff=g["po"])  # noqa: E731
        wins_ = [g for g in gs if g["s"] > g["os"]]
        losses_ = [g for g in gs if g["s"] < g["os"]]
        mypicks = [p for p in picks if p["owner"] == N(o)]
        early = defaultdict(int)
        for p in mypicks:
            if p["round"] <= 3 and p.get("pos"):
                early[p["pos"]] += 1
        individuals.append(dict(
            owner=N(o), seasons=sorted(seasons_by[o], key=lambda r: r["year"]),
            high=g_(top(lambda g: g["s"])), low=g_(top(lambda g: g["s"] if g["s"] > 0 else 999, rev=False)),
            big_win=g_(top(lambda g: g["s"] - g["os"], pool=wins_)), worst_loss=g_(top(lambda g: g["os"] - g["s"], pool=losses_)),
            win_streak=streak(reg_g, "W"), lose_streak=streak(reg_g, "L"),
            playoff=[sum(g["s"] > g["os"] for g in po_g), sum(g["s"] < g["os"] for g in po_g)],
            close=[sum(g["s"] > g["os"] for g in close), sum(g["s"] < g["os"] for g in close)],
            best_pick=(sorted(mypicks, key=lambda p: -p["delta"]) or [None])[0],
            worst_pick=(sorted([p for p in mypicks if p["round"] <= 3], key=lambda p: p["delta"]) or [None])[0],
            early_pos=dict(early), picks_n=len(mypicks)))
    individuals.sort(key=lambda r: r["owner"].lower())

    alltime = dict(table=table, h2h=dict(owners=owners, m=matrix), records=rec, champions=champions[::-1],
                   luck_seasons=sorted(luck_seasons, key=lambda r: -r["luck"]), bench=bench, draft=draft)

    # ---- current season
    current = None
    S = seasons[years[-1]] if years else None
    if S and not S["complete"]:
        reg = [m for m in S["matchups"] if not m["playoff"]]
        exp, act, nweeks, aprec = allplay(reg)
        scores = defaultdict(dict)
        wl = defaultdict(lambda: [0, 0, 0])
        pa = defaultdict(float)
        for m in reg:
            for o, s, os_ in ((m["a"], m["a_score"], m["b_score"]), (m["b"], m["b_score"], m["a_score"])):
                scores[o][m["week"]] = s
                wl[o][0 if s > os_ else 1 if s < os_ else 2] += 1
                pa[o] += os_
        weeks = sorted({m["week"] for m in reg})
        teamname = {t["owner_id"]: t["team_name"] for t in S["teams"]}
        rows = []
        for t in S["teams"]:
            o = t["owner_id"]
            w, l, ti = wl[o]
            g = max(1, w + l + ti)
            ap = exp[o] / max(1, nweeks)
            rows.append(dict(id=o, owner=N(o), team=teamname[o], w=w, l=l, t=ti, pf=round(sum(scores[o].values()), 1),
                             pa=round(pa[o], 1), allplay=round(ap, 3), luck=round(act[o] - exp[o], 1),
                             ap_w=aprec[o][0], ap_l=aprec[o][1], ap_t=aprec[o][2],
                             power=round(0.65 * ap + 0.35 * (w + 0.5 * ti) / g, 3),
                             high=max(scores[o].values(), default=0)))
        # playoff odds: Monte Carlo over the remaining regular-season schedule
        P, sims = S.get("playoff_teams", 4), 5000
        rnd = random.Random(7)
        mu = {r["id"]: statistics.mean(scores[r["id"]].values()) if scores[r["id"]] else 110 for r in rows}
        sd = {r["id"]: statistics.pstdev(scores[r["id"]].values()) if len(scores[r["id"]]) > 2 else 22 for r in rows}
        made = defaultdict(int)
        rem = S.get("remaining", [])
        for _ in range(sims):
            W = {r["id"]: r["w"] + 0.5 * r["t"] for r in rows}
            PF = {r["id"]: r["pf"] for r in rows}
            for a, b in rem:
                sa, sb = rnd.gauss(mu[a], sd[a]), rnd.gauss(mu[b], sd[b])
                W[a if sa > sb else b] += 1
                PF[a] += sa
                PF[b] += sb
            for o in sorted(W, key=lambda o: (-W[o], -PF[o]))[:P]:
                made[o] += 1
        for r in rows:
            r["odds"] = round(made[r["id"]] / sims, 3)
        rows.sort(key=lambda r: -r["power"])
        bench_now = defaultdict(float)
        for l in S.get("lineups", []):
            bench_now[N(l["owner"])] += max(0.0, l["optimal"] - l["actual"])
        current = dict(year=int(years[-1]), weeks_done=len(weeks), reg_weeks=S["reg_weeks"], playoff_teams=P,
                       remaining_weeks=S["reg_weeks"] - (weeks[-1] if weeks else 0), standings=rows,
                       weekly=dict(weeks=weeks, series=[dict(owner=r["owner"], scores=[scores[r["id"]].get(w) for w in weeks])
                                                        for r in rows]),
                       bench={k: round(v, 1) for k, v in bench_now.items()})
    return dict(key=lg["key"], name=lg["name"], years=[int(y) for y in years], alltime=alltime, current=current, injuries=injuries,
                individuals=individuals, awards=awards)


# ----------------------------------------------------------------------------- render
def encrypt(data: bytes, password: str) -> dict:
    """AES-256-GCM with a PBKDF2-SHA256 key. The browser decrypts it with WebCrypto."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    iters, salt, iv = 310_000, os.urandom(16), os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iters).derive(password.encode())
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return dict(enc=dict(iter=iters, salt=b64(salt), iv=b64(iv), ct=b64(AESGCM(key).encrypt(iv, data, None))))


def render(leagues, sample, password=None, filename="index.html"):
    dash = dict(generated=dt.datetime.now().strftime("%b %-d, %Y"), sample=sample,
                leagues=[compute(lg) for lg in leagues])
    tpl = (ROOT / "template.html").read_text()
    if password:
        dash = encrypt(json.dumps(dash, separators=(",", ":")).encode(), password)
    payload = json.dumps(dash, separators=(",", ":")).replace("</", "<\\/")
    OUT.mkdir(exist_ok=True)
    out = OUT / filename
    out.write_text(tpl.replace('"__DASH_DATA__"', payload))
    print(f"Wrote {out}" + (" (password-locked)" if password else " (NOT locked)"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true", help="use made-up data")
    ap.add_argument("--password", help="lock the page with this password (or set DASH_PASSWORD)")
    args = ap.parse_args()
    load_env()
    password = args.password or os.environ.get("DASH_PASSWORD")
    if args.sample:
        render(sample_leagues(), True, password)
        return
    cfg = json.loads((ROOT / "leagues.json").read_text())
    s2, swid = os.environ.get("ESPN_S2"), os.environ.get("ESPN_SWID")
    leagues = []
    for c in cfg["leagues"]:
        print(f"League: {c['name']}")
        leagues.append(fetch_league(c, s2, swid))
    # Per-league passwords: PASSWORD_<KEY> in .env gives that league its own page, docs/<key>.html.
    per_league = {lg["key"]: os.environ.get(f"PASSWORD_{lg['key'].upper()}") for lg in leagues}
    if any(per_league.values()):
        links = []
        for lg in leagues:
            pw = per_league[lg["key"]] or password
            if not pw:
                print(f"  {lg['name']}: no PASSWORD_{lg['key'].upper()} or DASH_PASSWORD set, skipping its page")
                continue
            render([lg], False, pw, f"{lg['key']}.html")
            links.append(f'<a href="{lg["key"]}.html">{lg["name"]}</a>')
        (OUT / "index.html").write_text(INDEX_PAGE.replace("__LINKS__", "\n    ".join(links)))
        print(f"Wrote {OUT / 'index.html'} (league menu)")
        return
    render(leagues, False, password)


INDEX_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Fantasy Leagues</title>
<style>
  body{margin:0;min-height:100vh;display:grid;place-items:center;color:#f2f2f2;font:16px/1.4 -apple-system,system-ui,sans-serif;
       background:radial-gradient(ellipse at 50% -10%,#2f9a3a 0%,#14601f 30%,#093a12 62%,#041a08 100%) fixed}
  main{display:grid;gap:12px;padding:26px 22px;width:min(380px,90vw);background:linear-gradient(#1b1b1b,#070707);border:1px solid #000;border-radius:10px;
       box-shadow:inset 0 1px 0 rgba(255,255,255,.08),0 10px 40px rgba(0,0,0,.6)}
  h1{margin:0 0 6px;text-align:center;color:#fff;font:italic 800 30px/1 "HelveticaNeue-CondensedBold","Helvetica Neue Condensed Bold","Arial Narrow Bold","Arial Narrow",Impact,sans-serif;
     font-stretch:condensed;text-transform:uppercase;text-shadow:0 2px 0 rgba(0,0,0,.5)}
  a{display:block;padding:13px 18px;border-radius:6px;color:#fff;text-decoration:none;text-align:center;border:1px solid #0b3d0e;
    background:linear-gradient(#5be04a,#2ea227 55%,#1d7f1c);text-shadow:0 1px 0 rgba(0,0,0,.45);box-shadow:inset 0 1px 0 rgba(255,255,255,.3);
    font:italic 800 19px/1.1 "HelveticaNeue-CondensedBold","Helvetica Neue Condensed Bold","Arial Narrow Bold","Arial Narrow",Impact,sans-serif;font-stretch:condensed;text-transform:uppercase;letter-spacing:.03em}
  a:hover{filter:brightness(1.1)}
</style></head>
<body><main>
    <h1>Pick your league</h1>
    __LINKS__
</main></body></html>
"""


if __name__ == "__main__":
    main()
