#!/usr/bin/env python3
"""
CBB upset-watch alerts  (no AI, no usage - runs on your computer)

Reads your rating list, watches ESPN's live men's college basketball
scoreboard, and sends a notification to your phone (ntfy app) when the
higher-rated team is in trouble:

  rated 7.0+ better, at home        ->  losing
  rated 10.0+ better, neutral court ->  losing
  rated 12.0+ better, on the road   ->  losing
  rated 5.0 - 6.9 better, anywhere  ->  down 8 or more
  Power 4 team (ACC, Big Ten, Big 12, SEC) rated 3.0 - 6.9 better,
  at home                           ->  losing
  ("losing" means behind; a tie doesn't count)

Alerts only start at 14:00 left in the 1st half, and keep going through
the 2nd half and overtime. Each alert shows the score, time, and rating diff.

RATINGS FILE
  A CSV with the same columns as your daily sheet:
      Favorite, Opponent, Avg Rating Diff   (other columns are ignored)
  A negative diff means the opponent is the higher-rated team.
  In Google Sheets: File > Download > Comma-separated values (.csv)
  You can also pass a "Publish to web" CSV link instead of a file.

RUN
  python3 cbb_alerts.py ratings.csv
  python3 cbb_alerts.py ratings.csv --test        (sends one test alert)
  Mac, keep the computer awake while it runs:
  caffeinate -i python3 cbb_alerts.py ratings.csv

It checks every 5 seconds, re-reads the ratings file if you change it,
and stops by itself when every watched game is final.
"""

import argparse
import csv
import difflib
import io
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime

# ---------------------------------------------------------------- settings
NTFY_TOPIC = "cbb-upsets-jh7x42qk"   # subscribe to this name in the ntfy app
CHECK_EVERY = 5                      # seconds between score checks
START_CLOCK_1ST_HALF = 14 * 60       # start alerting at 14:00 left in 1st half
COOLDOWN = 300                       # min seconds between alerts for one game

P4_CONFERENCES = {"2": "ACC", "7": "Big Ten", "8": "Big 12", "23": "SEC"}


def alert_reason(g, margin):
    """margin = higher-rated score minus lower-rated score.
    Returns a short description of the rule that fired, or None."""
    edge, site = g["edge"], g.get("hi_site")
    if margin < 0:
        if edge >= 7.0 and site == "H":
            return "Rated 7+ better at home, losing"
        if edge >= 10.0 and site == "N":
            return "Rated 10+ better on a neutral court, losing"
        if edge >= 12.0 and site == "A":
            return "Rated 12+ better on the road, losing"
        if 3.0 <= edge < 7.0 and site == "H" and g.get("hi_conf") in P4_CONFERENCES:
            return f"{P4_CONFERENCES[g['hi_conf']]} team rated 3-6.9 better at home, losing"
    if 5.0 <= edge < 7.0 and margin <= -8:
        return "Rated 5-6.9 better, down 8+"
    return None


def can_fire(g):
    """After ESPN data is attached: could any rule ever fire for this game?"""
    return alert_reason(g, -99) is not None


def watchable(g):
    """Games that any rule could fire on (checked again once ESPN data is attached)."""
    return g["edge"] >= 3.0


def pct_value(p):
    try:
        return int(str(p).replace("%", "").replace("+", ""))
    except (TypeError, ValueError):
        return None
# -------------------------------------------------------------------------

SCOREBOARD = ("https://site.api.espn.com/apis/site/v2/sports/basketball/"
              "mens-college-basketball/scoreboard?dates={date}&groups=50&limit=500")
UA = {"User-Agent": "Mozilla/5.0 (cbb-alerts personal script)"}

# Name cleanup so "Iowa St." matches ESPN's "Iowa State", "St. John's" matches
# "St. John's", "Miss. Valley St." matches "Mississippi Valley State", etc.
WORD_FIX = {
    "miss": "mississippi", "univ": "university", "u": "university",
    "se": "southeastern", "intl": "international", "tenn": "tennessee",
    "ark": "arkansas", "fla": "florida", "mt": "mount", "&": "and",
}
NAME_FIX = {  # whole-name fixes after cleanup (add your own if a game won't match)
    "uconn": "connecticut",
    "ole mississippi": "mississippi",
    "ole miss": "mississippi",
    "umass": "massachusetts",
    "unlv": "unlv",
    "lsu": "lsu",
    "vcu": "vcu",
    "smu": "smu",
    "ucf": "ucf",
    "byu": "byu",
    "tcu": "tcu",
    "usc": "usc",
    "uc davis": "uc davis",
    "nc state": "nc state",
    "north carolina state": "nc state",
    "southern california": "usc",
    "louisiana state": "lsu",
    "central florida": "ucf",
    "brigham young": "byu",
    "utrgv": "ut rio grande valley",
}


def norm(name):
    s = name.lower().replace("&", " and ")
    s = re.sub(r"[.'’()]", "", s)
    s = re.sub(r"[-/]", " ", s)
    toks = s.split()
    if not toks:
        return ""
    if toks[0] == "st":
        toks[0] = "saint"
    if toks[-1] == "st":
        toks[-1] = "state"
    toks = [WORD_FIX.get(t, t) for t in toks]
    s = " ".join(toks)
    return NAME_FIX.get(s, s)


def sim(a, b):
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def team_names(comp):
    t = comp.get("team", {})
    names = {t.get("location", ""), t.get("shortDisplayName", ""),
             t.get("abbreviation", ""), t.get("nickname", "")}
    return {norm(n) for n in names if n}


def name_score(rated, comp):
    r = norm(rated)
    return max((sim(r, n) for n in team_names(comp)), default=0.0)


# ---------------------------------------------------------------- ratings
def read_text(src):
    if re.match(r"https?://", src):
        with urllib.request.urlopen(urllib.request.Request(src, headers=UA), timeout=20) as r:
            return r.read().decode("utf-8-sig")
    with open(src, encoding="utf-8-sig") as f:
        return f.read()


def split_pct(text):
    """'Miami +99%' -> ('Miami', '+99%'); 'Miami' -> ('Miami', '')."""
    m = re.match(r"^(.*?)\s*([+-]?\d+)%\s*$", text.strip())
    if not m:
        return text.strip(), ""
    n = int(m.group(2))
    return m.group(1).strip(), f"{n:+d}%"


def load_ratings(src):
    rows = list(csv.DictReader(io.StringIO(read_text(src))))
    if not rows:
        sys.exit("Ratings file is empty.")

    def col(word):
        for k in rows[0].keys():
            if k and word in k.lower():
                return k
        sys.exit(f"Couldn't find a column with '{word}' in its name. "
                 f"Columns found: {list(rows[0].keys())}")

    fav_c, opp_c, diff_c = col("favorite"), col("opponent"), col("diff")
    site_c = next((k for k in rows[0].keys() if k and k.strip().lower() == "site"), None)
    FLIP = {"H": "A", "A": "H", "N": "N"}
    games = []
    for row in rows:
        # split "Miami +99%" into the name and its last-3 offense percentage
        fav, fav_pct = split_pct(row.get(fav_c) or "")
        opp, opp_pct = split_pct(row.get(opp_c) or "")
        raw = (row.get(diff_c) or "").strip().replace("+", "")
        if not fav or not opp or not raw:
            continue
        try:
            diff = float(raw)
        except ValueError:
            continue
        site = (row.get(site_c) or "").strip().upper()[:1] if site_c else ""  # favorite's site
        if diff >= 0:   # higher-rated team first
            hi, lo, hi_pct, lo_pct, hi_site = fav, opp, fav_pct, opp_pct, site
        else:
            hi, lo, hi_pct, lo_pct, hi_site = opp, fav, opp_pct, fav_pct, FLIP.get(site, "")
        games.append({"hi": hi, "lo": lo, "hi_pct": hi_pct, "lo_pct": lo_pct,
                      "hi_site": hi_site, "edge": round(abs(diff), 1)})
    return games


# ---------------------------------------------------------------- ESPN
def fetch_scoreboard(date):
    url = SCOREBOARD.format(date=date) + f"&_={int(time.time())}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=15) as r:
        return json.load(r).get("events", [])


def match_games(games, events):
    """Attach each rated game to an ESPN event. Returns (matched, unmatched)."""
    matched, unmatched = [], []
    for g in games:
        best, best_score = None, 0.0
        for ev in events:
            comps = ev.get("competitions", [{}])[0].get("competitors", [])
            if len(comps) != 2:
                continue
            for a, b in ((0, 1), (1, 0)):
                s = min(name_score(g["hi"], comps[a]), name_score(g["lo"], comps[b]))
                if s > best_score:
                    best, best_score = (ev["id"], a, b), s
        if best and best_score >= 0.8:
            ev = next(e for e in events if e["id"] == best[0])
            comp = ev["competitions"][0]
            hi_team = comp["competitors"][best[1]]
            site = ("N" if comp.get("neutralSite")
                    else {"home": "H", "away": "A"}.get(hi_team.get("homeAway"), g.get("hi_site", "")))
            matched.append({**g, "event": best[0], "hi_i": best[1], "lo_i": best[2],
                            "hi_id": str(hi_team.get("team", {}).get("id", "")),
                            "lo_id": str(comp["competitors"][best[2]].get("team", {}).get("id", "")),
                            "hi_site": site,
                            "hi_conf": str(hi_team.get("team", {}).get("conferenceId", ""))})
        else:
            unmatched.append(g)
    return matched, unmatched


def clock_seconds(text):
    text = (text or "0").strip()
    if ":" in text:
        m, s = text.split(":", 1)
        return int(m) * 60 + float(s)
    try:
        return float(text)
    except ValueError:
        return 0.0


def period_label(status):
    if status.get("type", {}).get("name") == "STATUS_HALFTIME":
        return "Halftime"
    p = status.get("period", 0)
    return {1: "1st half", 2: "2nd half", 3: "OT"}.get(p, f"{p - 2}OT")


# ---------------------------------------------------------------- notify
def notify(topic, title, body, priority="high", tags="basketball,rotating_light"):
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}", data=body.encode("utf-8"), method="POST",
        headers={"Title": title.encode("ascii", "ignore").decode(),
                 "Priority": priority, "Tags": tags})
    try:
        urllib.request.urlopen(req, timeout=10).read()
        return True
    except Exception as e:
        print(f"  !! notification failed: {e}")
        return False


def describe(margin):
    if margin < 0:
        return f"down {-margin}"
    if margin == 0:
        return "tied"
    return f"up only {margin}"


# ---------------------------------------------------------------- main loop
def run(args):
    today = datetime.now().strftime("%Y%m%d")
    date = args.date or today
    # games_date.txt holds the day the ratings list is for; use it when it's today or later
    if not args.date and os.path.exists("games_date.txt"):
        listed = open("games_date.txt").read().strip()
        if re.fullmatch(r"\d{8}", listed) and listed >= today:
            date = listed
    games = [g for g in load_ratings(args.ratings) if watchable(g)]
    print(f"{len(games)} games rated 3.0+ better in your list.")

    events = fetch_scoreboard(date)
    matched, unmatched = match_games(games, events)
    matched = [g for g in matched if can_fire(g)]
    print(f"Watching {len(matched)} games on ESPN's {date} scoreboard:")
    for g in sorted(matched, key=lambda x: -x["edge"]):
        print(f"  +{g['edge']:>4}  {g['hi']} vs {g['lo']}")
    for g in unmatched:
        print(f"  ?? couldn't find {g['hi']} vs {g['lo']} on ESPN (check spelling, "
              f"or add it to NAME_FIX)")
    if not matched:
        print("Nothing to watch today.")
        return

    state = {}            # event id -> {"active": bool, "last": float}
    mtime = os.path.getmtime(args.ratings) if os.path.exists(args.ratings) else None
    print(f"Checking every {args.interval}s. Alerts go to ntfy topic: {args.topic}\n")
    stop_at = time.time() + args.max_minutes * 60 if args.max_minutes else None
    if args.max_minutes:   # cloud run: tell the phone the watcher is on
        notify(args.topic, f"Watching {len(matched)} games",
               f"Upset alerts are running for {date[4:6]}/{date[6:]}. "
               "You'll get a notification when a rule hits.",
               priority="low", tags="basketball")

    while True:
        if stop_at and time.time() >= stop_at:
            print("Reached the time limit for this run; the next run takes over.")
            open("continue.flag", "w").write("games still going\n")
            return
        # re-read ratings if the file changed
        if mtime and os.path.getmtime(args.ratings) != mtime:
            mtime = os.path.getmtime(args.ratings)
            games = [g for g in load_ratings(args.ratings) if watchable(g)]
            matched, unmatched = match_games(games, events)
            matched = [g for g in matched if can_fire(g)]
            print(f"[{datetime.now():%H:%M:%S}] ratings file changed, now watching {len(matched)} games")

        try:
            events = fetch_scoreboard(date)
        except Exception as e:
            print(f"[{datetime.now():%H:%M:%S}] scoreboard error: {e}")
            if "CERTIFICATE" in str(e).upper():
                print("  Mac fix: open Applications > Python 3.x > 'Install Certificates.command'")
            time.sleep(args.interval)
            continue

        by_id = {ev["id"]: ev for ev in events}
        all_final = True
        for g in matched:
            ev = by_id.get(g["event"])
            if not ev:
                continue
            comp = ev["competitions"][0]
            status = comp.get("status") or ev.get("status", {})
            st = status.get("type", {}).get("state")
            if st != "post":
                all_final = False
            if st != "in":
                continue
            period = status.get("period", 0)
            clock = clock_seconds(status.get("displayClock"))
            if period == 1 and clock > START_CLOCK_1ST_HALF:
                continue

            c = comp["competitors"]
            # ESPN can reorder the two teams during the day, so find them by team id every time
            ids = {str(x.get("team", {}).get("id", "")): i for i, x in enumerate(c)}
            if g.get("hi_id") in ids and g.get("lo_id") in ids:
                g["hi_i"], g["lo_i"] = ids[g["hi_id"]], ids[g["lo_id"]]
                g["hi_site"] = ("N" if comp.get("neutralSite")
                                else {"home": "H", "away": "A"}.get(c[g["hi_i"]].get("homeAway"), g.get("hi_site", "")))
            hs, ls = int(c[g["hi_i"]].get("score") or 0), int(c[g["lo_i"]].get("score") or 0)
            margin = hs - ls
            s = state.setdefault(g["event"], {"active": False, "last": 0.0})
            rule = alert_reason(g, margin)
            if rule:
                if not s["active"] and time.time() - s["last"] >= COOLDOWN:
                    hi_name = c[g["hi_i"]]["team"].get("shortDisplayName", g["hi"])
                    lo_name = c[g["lo_i"]]["team"].get("shortDisplayName", g["lo"])
                    when = period_label(status)
                    if when != "Halftime":
                        when = f"{status.get('displayClock', '')} {when}"
                    def tag(comp_team, pct):
                        where = ("neutral" if comp.get("neutralSite")
                                 else comp_team.get("homeAway", ""))
                        parts = [p for p in (pct, where) if p]
                        return f" ({', '.join(parts)})" if parts else ""
                    hi_tag = tag(c[g["hi_i"]], g.get("hi_pct"))
                    lo_tag = tag(c[g["lo_i"]], g.get("lo_pct"))
                    title = f"{hi_name} {describe(margin)}"
                    body = (f"{hi_name}{hi_tag} {hs}, {lo_name}{lo_tag} {ls} - {when}\n"
                            f"Rating diff: +{g['edge']:.1f}")
                    body += f"\n{rule}"
                    print(f"[{datetime.now():%H:%M:%S}] ALERT  {title} | {body.replace(chr(10), ' | ')}")
                    if notify(args.topic, title, body):
                        s["active"], s["last"] = True, time.time()
            else:
                s["active"] = False   # re-arm once the game is back outside the alert zone

        if not all_final and not any(
                (by_id.get(g["event"], {}).get("competitions", [{}])[0].get("status", {})
                 .get("type", {}).get("state")) == "in" for g in matched):
            starts = [datetime.fromisoformat(by_id[g["event"]]["date"].replace("Z", "+00:00")).timestamp()
                      for g in matched if g["event"] in by_id and by_id[g["event"]].get("date")]
            upcoming = [t for t in starts if t > time.time()]
            if upcoming and min(upcoming) - time.time() > 15 * 60:
                time.sleep(60)   # nothing live and first tip is 15+ min away: check once a minute
                continue
        if all_final:
            print("All watched games are final. Done.")
            return
        time.sleep(args.interval)


def main():
    p = argparse.ArgumentParser(description="College basketball upset alerts")
    p.add_argument("ratings", help="ratings CSV file or CSV link")
    p.add_argument("--topic", default=NTFY_TOPIC, help="ntfy topic name")
    p.add_argument("--interval", type=int, default=CHECK_EVERY, help="seconds between checks")
    p.add_argument("--date", help="scoreboard date YYYYMMDD (default: today)")
    p.add_argument("--test", action="store_true", help="send a test notification and exit")
    p.add_argument("--max-minutes", type=float, default=0,
                   help="stop after this many minutes (used by the cloud runner)")
    args = p.parse_args()
    args.topic = os.environ.get("NTFY_TOPIC") or args.topic
    if args.test:
        ok = notify(args.topic, "Kansas down 6",
                    "Kansas (+45%, home) 31, Northern Iowa (-12%, away) 37 - 8:42 2nd half\nRating diff: +7.0\n(test alert)")
        print("Test alert sent." if ok else "Test alert failed.")
        return
    try:
        run(args)
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
