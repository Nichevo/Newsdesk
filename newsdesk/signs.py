"""Early signs and blind spots: could we have seen a big story coming, and who missed it.

Early signs. A story "breaks" when 10 different outlets start carrying it within 24 hours (BIG_OUTLETS,
BIG_HOURS), or when it is the biggest story on a storyline's turning-point day (see snapshots.py). For each
one, Newsdesk looks back LOOK_DAYS before its first article for faint earlier signs:
* articles that name the same people, organisations or places (story_entities) and are close in meaning
  (the kept article vectors against the story's vector; see group.py), from stories that never got big;
* days when GDELT counted far more conflict events than usual for the story's countries;
* days when readers of the storyline's Wikipedia pages jumped.
Each sign is labelled by where it came from (a Telegram channel, an outlet based in the story's country,
a state-owned outlet elsewhere, another outlet, GDELT or Wikipedia), so the page can show which kinds of
source usually come first, by how much, and how often they raise false alarms: a jump in what that kind of
source says about a country that is not followed by a big story about that country within ALARM_DAYS.

Blind spots. A big story here is one 15+ outlets from 4+ countries carried (BLIND_OUTLETS, BLIND_COUNTRIES).
For one country's outlets: the big stories they did not carry at all, or only BLIND_LATE_DAYS or more after
everyone else. The same for one outlet (big stories that other outlets from its own country carried).

Uses only what is collected already; no model. Runs every few hours (light step).
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta, timezone

import numpy as np

from newsdesk import group, perspectives

METHOD = 1
BIG_OUTLETS = 10         # different outlets ...
BIG_HOURS = 24           # ... starting to carry a story within this many hours: it broke
LOOK_DAYS = 30           # how far back to look for signs
CHECK_DAYS = 45          # stories that broke in these days are checked (first run fills these in)
MAX_CANDIDATES = 5000    # earlier articles compared per story (those naming the most of its names first)
SMALL_COUNTRY = 3000     # a country alone is a usable link only when fewer articles named it in the window
MAX_SIGNS = 12
SIGN_BELOW_JOIN = 0.12   # a sign is at least this close: the model's join limit (same story) less this
COUNTRY_ONLY_EXTRA = 0.05  # and this much closer when only a country is shared
GDELT_TIMES = 2.0        # GDELT conflict events this many times the usual day ...
GDELT_LEAST = 30         # ... and at least this many
WIKI_TIMES = 3.0         # Wikipedia readers this many times the 14 days before ...
WIKI_LEAST = 500         # ... and at least this many
JUMP_TIMES = 3.0         # a kind of source saying this many times more than usual about a country ...
JUMP_LEAST = 5           # ... and at least this many articles in the day, is a "jump" (for false alarms)
ALARM_DAYS = 14          # a jump not followed by a big story about the country within this many days is a false alarm
TABLE_DAYS = 90          # the sources table looks at this many days
BLIND_OUTLETS = 15
BLIND_COUNTRIES = 4
BLIND_LATE_DAYS = 2

KINDS = {"telegram": "Telegram channels", "local": "Outlets in the story's country", "state": "State-owned outlets elsewhere",
         "outlet": "Other outlets", "gdelt": "GDELT events above usual", "wikipedia": "Wikipedia readers jump"}


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def _t(s: str) -> datetime:
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _split(s: str | None) -> list[str]:
    return [x for x in (s or "").split(",") if x]


# ------------------------------------------------------------------------------------------- which stories broke

def broke_at(times: list[tuple[str, str]], outlets: int = BIG_OUTLETS, hours: float = BIG_HOURS) -> tuple[str, int] | None:
    """When a story broke, from (outlet, time) pairs: the time the 10th outlet started, the first time 10 outlets
    started within 24 hours of each other. Returns (time, outlets that started in the 24 hours up to it) or None."""
    first: dict[str, datetime] = {}
    for o, t in times:
        if o and t:
            tt = _t(t)
            if o not in first or tt < first[o]:
                first[o] = tt
    ts = sorted(first.values())
    win = timedelta(hours=hours)
    for i in range(len(ts) - outlets + 1):
        if ts[i + outlets - 1] - ts[i] <= win:
            end = ts[i + outlets - 1]
            return _iso(end), sum(1 for x in ts if end - win <= x <= end)
    return None


def find_big(con, now: datetime) -> int:
    """Add stories that broke in the last CHECK_DAYS. Returns how many were added."""
    since = _iso(now - timedelta(days=CHECK_DAYS))
    # stories made again (grouping changed) or merged away: forget them, they are found again under their new ids
    con.execute("DELETE FROM early_signs WHERE story_id NOT IN (SELECT id FROM stories WHERE status<>'merged')")
    con.execute("DELETE FROM big_stories WHERE story_id NOT IN (SELECT id FROM stories WHERE status<>'merged')")
    have = {r[0] for r in con.execute("SELECT story_id FROM big_stories")}
    n = 0
    for st in con.execute("SELECT id, countries FROM stories WHERE status<>'merged' AND outlets>=? AND last_seen>=?",
                          (BIG_OUTLETS, since)).fetchall():
        if st["id"] in have:
            continue
        times = con.execute("SELECT s.outlet_id, a.seen_at FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
                            "JOIN sources s ON s.id=a.source_id WHERE sa.story_id=?", (st["id"],)).fetchall()
        b = broke_at([(r[0], r[1]) for r in times])
        if b and b[0] >= since:
            line = con.execute("SELECT storyline_id FROM storyline_stories WHERE story_id=?", (st["id"],)).fetchone()
            con.execute("INSERT INTO big_stories(story_id, broke_at, why, outlets_24h, storyline_id, countries, method) "
                        "VALUES (?,?,?,?,?,?,?)", (st["id"], b[0], "outlets", b[1], line[0] if line else None, st["countries"], METHOD))
            have.add(st["id"])
            n += 1
    n += _turning_points(con, now, have)
    return n


def _turning_points(con, now: datetime, have: set[int]) -> int:
    """The biggest story of each storyline turning-point day (a day far above the storyline's usual size)."""
    from newsdesk import snapshots
    since = (now - timedelta(days=CHECK_DAYS)).date().isoformat()
    n = 0
    for (lid,) in con.execute("SELECT DISTINCT storyline_id FROM snapshots WHERE day>=? AND size>=?",
                              (since, snapshots.TURN_LEAST)).fetchall():
        rows = [dict(r) for r in con.execute("SELECT day, size FROM snapshots WHERE storyline_id=? AND day>=? ORDER BY day",
                                             (lid, (now - timedelta(days=CHECK_DAYS + 30)).date().isoformat()))]
        sizes: list[float] = []
        for r in rows:
            before = sorted(sizes[-14:])
            med = before[len(before) // 2] if before else 0
            turn = r["size"] >= snapshots.TURN_LEAST and r["size"] >= snapshots.TURN_TIMES * max(1, med) and len(before) >= 3
            sizes.append(r["size"] or 0)
            if not turn or r["day"] < since:
                continue
            nxt = (date.fromisoformat(r["day"]) + timedelta(days=1)).isoformat()
            top = con.execute("SELECT st.id, st.countries FROM storyline_stories ls JOIN stories st ON st.id=ls.story_id "
                              "JOIN story_articles sa ON sa.story_id=st.id JOIN articles a ON a.id=sa.article_id "
                              "WHERE ls.storyline_id=? AND st.status<>'merged' AND a.seen_at>=? AND a.seen_at<? "
                              "GROUP BY st.id ORDER BY COUNT(*) DESC LIMIT 1", (lid, r["day"], nxt)).fetchone()
            if top and top[0] not in have:
                con.execute("INSERT INTO big_stories(story_id, broke_at, why, outlets_24h, storyline_id, countries, method) "
                            "VALUES (?,?,?,?,?,?,?)", (top[0], r["day"] + "T12:00:00+00:00", "turning", None, lid, top[1], METHOD))
                have.add(top[0])
                n += 1
    return n


# ------------------------------------------------------------------------------------------- looking back

def _kind(r, countries: set[str]) -> str:
    if r["skind"] == "telegram":
        return "telegram"
    if r["country"] and r["country"] in countries:
        return "local"
    if r["ownership"] in ("state", "party"):
        return "state"
    return "outlet"


def _story_vec(con, sid: int) -> np.ndarray | None:
    r = con.execute("SELECT v FROM vec.svec WHERE story_id=?", (sid,)).fetchone()
    if r:
        return group.unit(group.unpack32(r[0]))
    vs = [group.unpack16(x[0]) for x in con.execute(
        "SELECT v.v FROM vec.avec v JOIN story_articles sa ON sa.article_id=v.article_id WHERE sa.story_id=? LIMIT 200", (sid,))]
    return group.unit(np.mean(vs, axis=0)) if vs else None


def look_back(con, s: dict, big) -> list[dict]:
    """Earlier signs for one big story (a big_stories row). Returns the signs (not saved)."""
    sid = big["story_id"]
    st = con.execute("SELECT first_seen, started_at, countries FROM stories WHERE id=?", (sid,)).fetchone()
    start = _t(st["first_seen"])
    broke = _t(big["broke_at"])
    lo = _iso(start - timedelta(days=LOOK_DAYS))
    countries = set(_split(st["countries"]))
    ents = [r[0] for r in con.execute("SELECT entity_id FROM story_entities WHERE story_id=? ORDER BY articles DESC LIMIT 8", (sid,))]
    countries |= {e.split(":", 1)[1] for e in ents if e.startswith("country:")}
    ents = list(dict.fromkeys(ents + [f"country:{c}" for c in countries]))
    signs: list[dict] = []
    if ents:
        q = ",".join("?" * len(ents))
        cand = con.execute(
            f"SELECT a.id, a.seen_at, GROUP_CONCAT(m.entity_id) ents FROM mentions m JOIN articles a ON a.id=m.article_id "
            f"WHERE m.entity_id IN ({q}) AND a.seen_at>=? AND a.seen_at<? AND a.wire_of IS NULL GROUP BY a.id",
            (*ents, lo, st["first_seen"])).fetchall()
        per_country: dict[str, int] = {}
        for r in cand:
            for e in set(r["ents"].split(",")):
                if e.startswith("country:"):
                    per_country[e] = per_country.get(e, 0) + 1
        keep = []
        for r in cand:
            es = set(r["ents"].split(","))
            named = [e for e in es if not e.startswith("country:")]
            small = [e for e in es if e.startswith("country:") and per_country.get(e, 0) <= SMALL_COUNTRY]
            if named or small:
                keep.append((len(named) * 2 + len(small), r["seen_at"], r["id"], es))
        keep.sort(key=lambda x: (-x[0], x[1]))
        keep = keep[:MAX_CANDIDATES]
        signs = _close(con, s, sid, broke, countries, keep)
    signs += _gdelt(con, countries, start, broke)
    if big["storyline_id"]:
        signs += _wiki(con, big["storyline_id"], start, broke)
    return signs


def _close(con, s: dict, sid: int, broke: datetime, countries: set[str], keep: list) -> list[dict]:
    if not keep:
        return []
    ids = [k[2] for k in keep]
    shared = {k[2]: k[3] for k in keep}
    vecs: dict[int, tuple[str, np.ndarray]] = {}
    for part in group.chunks(ids):
        for r in con.execute(f"SELECT article_id, model, v FROM vec.avec WHERE article_id IN ({','.join('?' * len(part))})", part):
            vecs[r[0]] = (r[1], group.unpack16(r[2]))
    sv = _story_vec(con, sid)
    info: dict[int, dict] = {}
    for part in group.chunks(ids):
        for r in con.execute(
                f"SELECT a.id, a.headline, a.language, a.seen_at, s.kind skind, o.id oid, o.name outlet, o.country, o.ownership, "
                f"(SELECT t.text FROM translations t WHERE t.article_id=a.id AND t.field='headline' ORDER BY t.made_at DESC LIMIT 1) en, "
                f"(SELECT sa.story_id FROM story_articles sa WHERE sa.article_id=a.id LIMIT 1) story_id, "
                f"(SELECT st.outlets FROM story_articles sa JOIN stories st ON st.id=sa.story_id WHERE sa.article_id=a.id LIMIT 1) st_outlets "
                f"FROM articles a JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
                f"WHERE a.id IN ({','.join('?' * len(part))})", part):
            info[r["id"]] = r
    best: dict[str, dict] = {}
    for aid in ids:
        r = info.get(aid)
        if r is None or r["story_id"] == sid or (r["st_outlets"] or 0) >= BIG_OUTLETS:
            continue                       # in this story already, or in another loud story: not a faint sign
        es = shared[aid]
        named = sorted(e for e in es if not e.startswith("country:"))
        sim = None
        if aid in vecs and sv is not None and vecs[aid][1].shape == sv.shape:
            model, v = vecs[aid]
            sim = float(np.dot(group.unit(v), sv))
            need = group.limit_for(s, model, "join") - SIGN_BELOW_JOIN + (0 if named else COUNTRY_ONLY_EXTRA)
            if sim < need:
                continue
        elif len(named) < 2:               # no vector (slimmed, or not embedded): two shared names needed
            continue
        key = f"s{r['story_id']}" if r["story_id"] else f"a{aid}"
        if key in best and (best[key]["sim"] or 0) >= (sim or 0):
            continue
        lead = (broke - _t(r["seen_at"])).total_seconds() / 3600
        best[key] = {"ref": f"a:{aid}", "kind": _kind(r, countries), "at": r["seen_at"], "lead_hours": round(lead, 1),
                     "what": perspectives.english(r) or r["headline"], "article_id": aid, "outlet": r["outlet"] or r["oid"],
                     "sim": None if sim is None else round(sim, 3), "shared": ",".join(sorted(es))}
    out = sorted(best.values(), key=lambda x: (-(x["sim"] or 0), x["at"]))[:MAX_SIGNS]
    return sorted(out, key=lambda x: x["at"])


def _usual(xs: list[float]) -> float:
    return statistics.median(xs) if xs else 0.0


def _gdelt(con, countries: set[str], start: datetime, broke: datetime) -> list[dict]:
    out = []
    lo = (start - timedelta(days=LOOK_DAYS)).date()
    for c in sorted(countries)[:4]:
        hist = [r[0] for r in con.execute(
            "SELECT SUM(events) FROM gdelt_daily WHERE country=? AND quad IN (3,4) AND day>=? AND day<? GROUP BY day",
            (c, (lo - timedelta(days=365)).isoformat(), lo.isoformat()))]
        usual = _usual(hist)
        if len(hist) < 60 or usual <= 0:
            continue
        run: list[tuple[str, float]] = []
        days = con.execute("SELECT day, SUM(events) n FROM gdelt_daily WHERE country=? AND quad IN (3,4) AND day>=? AND day<? "
                           "GROUP BY day ORDER BY day", (c, lo.isoformat(), start.date().isoformat())).fetchall()
        for d, n in [(r[0], r[1]) for r in days] + [("9999", 0)]:
            if n >= GDELT_LEAST and n >= GDELT_TIMES * usual:
                run.append((d, n))
            elif run:
                d0, n0 = max(run, key=lambda x: x[1])
                at = run[0][0] + "T12:00:00+00:00"
                out.append({"ref": f"g:{c}:{run[0][0]}", "kind": "gdelt", "at": at,
                            "lead_hours": round((broke - _t(at)).total_seconds() / 3600, 1),
                            "what": f"GDELT conflict events in {c} {n0 / usual:.1f}x usual"
                                    + (f" ({len(run)} days from {run[0][0]})" if len(run) > 1 else f" on {d0}"),
                            "article_id": None, "outlet": None, "sim": None, "shared": f"country:{c}"})
                run = []
    return out[-3:]


def _wiki(con, lid: int, start: datetime, broke: datetime) -> list[dict]:
    lo = (start - timedelta(days=LOOK_DAYS + 14)).date().isoformat()
    series: dict[str, list[tuple[str, float]]] = {}
    for r in con.execute("SELECT metric, substr(at,1,10) d, MAX(value) v FROM attention WHERE kind='storyline' AND target=? "
                         "AND source='wikipedia' AND at>=? AND at<? GROUP BY metric, d ORDER BY d",
                         (str(lid), lo, start.date().isoformat())):
        series.setdefault(r["metric"], []).append((r["d"], r["v"]))
    out = []
    edge = (start - timedelta(days=LOOK_DAYS)).date().isoformat()
    for m, xs in series.items():
        for i, (d, v) in enumerate(xs):
            before = [x[1] for x in xs[max(0, i - 14):i]]
            if d < edge or len(before) < 5:
                continue
            usual = _usual(before)
            if v >= WIKI_LEAST and v >= WIKI_TIMES * max(usual, 1):
                page = m.split(":", 2)[-1].replace("_", " ")
                at = d + "T12:00:00+00:00"
                out.append({"ref": f"w:{m}:{d}", "kind": "wikipedia", "at": at,
                            "lead_hours": round((broke - _t(at)).total_seconds() / 3600, 1),
                            "what": f"Wikipedia readers of {page} {v / max(usual, 1):.0f}x usual ({int(v):,})",
                            "article_id": None, "outlet": None, "sim": None, "shared": ""})
                break                       # the first jump per page is enough
    return out[:3]


def check(con, s: dict, now: datetime, limit: int = 40) -> int:
    """Look back for the big stories not looked at yet (newest first). Returns stories checked."""
    group.attach(con)
    rows = con.execute("SELECT * FROM big_stories WHERE checked_at IS NULL ORDER BY broke_at DESC LIMIT ?", (limit,)).fetchall()
    for big in rows:
        signs = look_back(con, s, big)
        with con:
            con.execute("DELETE FROM early_signs WHERE story_id=?", (big["story_id"],))
            con.executemany(
                "INSERT OR REPLACE INTO early_signs(story_id, ref, kind, at, lead_hours, what, article_id, outlet, sim, shared) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                [(big["story_id"], x["ref"], x["kind"], x["at"], x["lead_hours"], x["what"], x["article_id"], x["outlet"],
                  x["sim"], x["shared"]) for x in signs])
            first = min((x["at"] for x in signs), default=None)
            con.execute("UPDATE big_stories SET checked_at=?, signs=?, first_sign_at=? WHERE story_id=?",
                        (_iso(now), len(signs), first, big["story_id"]))
    return len(rows)


# ------------------------------------------------------------------------------------------- which sources come first

def sources_table(con, now: datetime) -> list[dict]:
    """Per kind of source: big stories it gave a sign for a day or more ahead, the median lead, and its false alarms."""
    since = _iso(now - timedelta(days=TABLE_DAYS))
    bigs = con.execute("SELECT story_id, broke_at, countries FROM big_stories WHERE checked_at IS NOT NULL AND broke_at>=?",
                       (since,)).fetchall()
    leads: dict[str, list[float]] = {}
    for b in bigs:
        per: dict[str, float] = {}
        for r in con.execute("SELECT kind, MAX(lead_hours) FROM early_signs WHERE story_id=? GROUP BY kind", (b[0],)):
            per[r[0]] = r[1]
        for k, h in per.items():
            if h >= 24:
                leads.setdefault(k, []).append(h / 24)
    jumps = _jumps(con, now)
    broke_by_country: dict[str, list[str]] = {}
    for b in con.execute("SELECT broke_at, countries FROM big_stories"):
        for c in _split(b[1]):
            broke_by_country.setdefault(c, []).append(b[0][:10])
    out = []
    for k in KINDS:
        js = jumps.get(k, [])
        false = 0
        for c, d in js:
            end = (date.fromisoformat(d) + timedelta(days=ALARM_DAYS)).isoformat()
            if not any(d <= x <= end for x in broke_by_country.get(c, [])):
                false += 1
        xs = leads.get(k, [])
        out.append({"kind": k, "name": KINDS[k], "stories": len(bigs), "signalled": len(xs),
                    "median_days": round(statistics.median(xs), 1) if xs else None,
                    "jumps": len(js), "false_alarms": false if js else None})
    return out


def _jumps(con, now: datetime) -> dict[str, list[tuple[str, str]]]:
    """(country, day) jumps per kind of source over the table's days, leaving out the last ALARM_DAYS (too soon to judge)."""
    lo = (now - timedelta(days=TABLE_DAYS + 14)).date()
    hi = (now - timedelta(days=ALARM_DAYS)).date()
    counts: dict[tuple[str, str], dict[str, int]] = {}
    for r in con.execute(
            "SELECT substr(a.seen_at,1,10) d, substr(m.entity_id,9) c, "
            "CASE WHEN s.kind='telegram' THEN 'telegram' WHEN o.country=substr(m.entity_id,9) THEN 'local' "
            "WHEN o.ownership IN ('state','party') THEN 'state' ELSE 'outlet' END k, COUNT(*) n "
            "FROM mentions m JOIN articles a ON a.id=m.article_id JOIN sources s ON s.id=a.source_id "
            "LEFT JOIN outlets o ON o.id=s.outlet_id WHERE m.entity_id LIKE 'country:%' AND a.wire_of IS NULL "
            "AND a.seen_at>=? AND a.seen_at<? GROUP BY 1,2,3", (lo.isoformat(), hi.isoformat())):
        counts.setdefault((r["k"], r["c"]), {})[r["d"]] = r["n"]
    for r in con.execute("SELECT day, country, SUM(events) n FROM gdelt_daily WHERE quad IN (3,4) AND day>=? AND day<? "
                         "GROUP BY day, country", ((lo - timedelta(days=30)).isoformat(), hi.isoformat())):
        counts.setdefault(("gdelt", r["country"]), {})[r["day"]] = r["n"]
    # only countries our own news names often enough to matter
    named = {r[0][8:] for r in con.execute("SELECT m.entity_id FROM mentions m JOIN articles a ON a.id=m.article_id "
                                            "WHERE m.entity_id LIKE 'country:%' AND a.seen_at>=? GROUP BY m.entity_id "
                                            "HAVING COUNT(*)>=50", (lo.isoformat(),))}
    start = (lo + timedelta(days=14)).isoformat()
    out: dict[str, list[tuple[str, str]]] = {}
    for (k, c), per in counts.items():
        if c not in named:
            continue
        days = sorted(per)
        allday = [(lo + timedelta(days=i)).isoformat() for i in range((hi - lo).days)]
        series = [per.get(d, 0) for d in allday]
        times = GDELT_TIMES if k == "gdelt" else JUMP_TIMES
        least = GDELT_LEAST if k == "gdelt" else JUMP_LEAST
        last = None
        for i, d in enumerate(allday):
            if d < start or not days:
                continue
            usual = _usual(series[max(0, i - 14):i])
            if series[i] >= least and series[i] >= times * max(usual, 1):
                if last is None or (date.fromisoformat(d) - date.fromisoformat(last)).days > 3:   # one jump per burst
                    out.setdefault(k, []).append((c, d))
                last = d
    return out


def save_table(con, now: datetime) -> None:
    rows = sources_table(con, now)
    with con:
        con.execute("DELETE FROM sign_sources")
        con.executemany("INSERT INTO sign_sources(kind, stories, signalled, median_days, jumps, false_alarms, made_at) "
                        "VALUES (?,?,?,?,?,?,?)", [(r["kind"], r["stories"], r["signalled"], r["median_days"], r["jumps"],
                                                    r["false_alarms"], _iso(now)) for r in rows])


def run(con, s: dict, now: datetime | None = None) -> int:
    if not s.get("signs_on", True):
        return 0
    now = now or datetime.now(timezone.utc)
    with con:
        find_big(con, now)
    n = check(con, s, now)
    made = con.execute("SELECT MAX(made_at) FROM sign_sources").fetchone()[0]
    if n or not made or _t(made) < now - timedelta(hours=20):
        save_table(con, now)
    return n


# ------------------------------------------------------------------------------------------- for the pages

def overview(con, days: int = 30, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    since = _iso(now - timedelta(days=days))
    bigs = [dict(r) for r in con.execute(
        "SELECT b.*, st.title, st.outlets, st.first_seen FROM big_stories b JOIN stories st ON st.id=b.story_id "
        "WHERE b.broke_at>=? ORDER BY b.broke_at DESC", (since,))]
    checked = [b for b in bigs if b["checked_at"]]
    leads = []
    for b in checked:
        b["lead_days"] = round((_t(b["broke_at"]) - _t(b["first_sign_at"])).total_seconds() / 86400, 1) if b["first_sign_at"] else None
        if b["lead_days"] is not None and b["lead_days"] >= 2:
            leads.append(b["lead_days"])
    for b in bigs[:60]:
        b["signs"] = [dict(r) for r in con.execute("SELECT * FROM early_signs WHERE story_id=? ORDER BY at", (b["story_id"],))]
    table = [dict(r) for r in con.execute("SELECT * FROM sign_sources")]
    for r in table:
        r["name"] = KINDS.get(r["kind"], r["kind"])
    return {"days": days, "big": len(bigs), "checked": len(checked), "with_signs": len(leads),
            "share": round(100 * len(leads) / len(checked)) if checked else None,
            "median_lead": round(statistics.median(leads), 1) if leads else None,
            "stories": bigs[:60], "sources": table, "waiting": len(bigs) - len(checked),
            "rules": {"outlets": BIG_OUTLETS, "hours": BIG_HOURS, "look_days": LOOK_DAYS, "alarm_days": ALARM_DAYS}}


def for_story(con, sid: int) -> dict | None:
    b = con.execute("SELECT * FROM big_stories WHERE story_id=?", (sid,)).fetchone()
    if not b:
        return None
    d = dict(b)
    d["signs"] = [dict(r) for r in con.execute("SELECT * FROM early_signs WHERE story_id=? ORDER BY at", (sid,))]
    return d


def _big_carriers(con, since: str) -> tuple[list, dict[int, dict[str, tuple[str, int]]]]:
    """Stories 15+ outlets from 4+ countries carried, and per story: outlet country -> (first time, outlets)."""
    stories = con.execute("SELECT id, title, first_seen, outlets, countries FROM stories WHERE status<>'merged' "
                          "AND outlets>=? AND first_seen>=? ORDER BY outlets DESC", (BLIND_OUTLETS, since)).fetchall()
    per: dict[int, dict[str, tuple[str, int]]] = {}
    for part in group.chunks([r["id"] for r in stories]):
        for r in con.execute(
                f"SELECT sa.story_id sid, COALESCE(o.country,'INT') c, MIN(a.seen_at) t, COUNT(DISTINCT o.id) n "
                f"FROM story_articles sa JOIN articles a ON a.id=sa.article_id JOIN sources s ON s.id=a.source_id "
                f"LEFT JOIN outlets o ON o.id=s.outlet_id WHERE sa.story_id IN ({','.join('?' * len(part))}) GROUP BY 1,2", part):
            per.setdefault(r["sid"], {})[r["c"]] = (r["t"], r["n"])
    keep = [r for r in stories if len([c for c in per.get(r["id"], {}) if c != "INT"]) >= BLIND_COUNTRIES]
    return keep, per


def blind_spots(con, country: str, days: int = 30, now: datetime | None = None) -> dict:
    """Big stories one country's outlets did not carry, or carried BLIND_LATE_DAYS or more late."""
    now = now or datetime.now(timezone.utc)
    since = _iso(now - timedelta(days=days))
    country = (country or "").upper()[:3]
    active = [dict(r) for r in con.execute(
        "SELECT o.country, COUNT(DISTINCT o.id) outlets FROM outlets o JOIN sources s ON s.outlet_id=o.id "
        "WHERE o.country IS NOT NULL AND s.last_new>=? GROUP BY o.country ORDER BY outlets DESC", (since,))]
    stories, per = _big_carriers(con, since)
    rows = []
    for st in stories:
        carriers = per.get(st["id"], {})
        mine = carriers.get(country)
        late = None
        if mine:
            late = (_t(mine[0]) - _t(st["first_seen"])).total_seconds() / 86400
        regions: dict[str, int] = {}
        for c, (_, n) in carriers.items():
            if c != country:
                reg = perspectives.REGIONS.get(c, c)
                regions[reg] = regions.get(reg, 0) + n
        status = "none" if not mine else "late" if late >= BLIND_LATE_DAYS else "on_time"
        rows.append({"story_id": st["id"], "title": st["title"], "first_seen": st["first_seen"], "outlets": st["outlets"],
                     "countries": st["countries"], "mine": mine[1] if mine else 0,
                     "late_days": None if late is None else round(late, 1), "status": status,
                     "carried_by": [k for k, _ in sorted(regions.items(), key=lambda kv: -kv[1])[:3]]})
    rows.sort(key=lambda r: ({"none": 0, "late": 1, "on_time": 2}[r["status"]], -r["outlets"]))
    return {"country": country, "days": days, "countries": active, "stories": rows,
            "missed": sum(r["status"] == "none" for r in rows), "late": sum(r["status"] == "late" for r in rows),
            "rules": {"outlets": BLIND_OUTLETS, "countries": BLIND_COUNTRIES, "late_days": BLIND_LATE_DAYS},
            "by_region": region_gaps(stories, per, [a["country"] for a in active if a["outlets"] >= 3])}


def region_gaps(stories, per: dict, countries: list[str]) -> dict:
    """Which countries' media skip which regions' big stories: share skipped, by the region the story is about."""
    regions: dict[str, list[int]] = {}
    for st in stories:
        for reg in {perspectives.REGIONS.get(c, c) for c in _split(st["countries"])}:
            regions.setdefault(reg, []).append(st["id"])
    cols = [r for r, ids in sorted(regions.items(), key=lambda kv: -len(kv[1])) if len(ids) >= 3][:8]
    table = []
    for c in countries[:25]:
        cells = []
        for reg in cols:
            ids = regions[reg]
            skipped = sum(1 for i in ids if c not in per.get(i, {}))
            cells.append(round(100 * skipped / len(ids)))
        table.append({"country": c, "skipped": cells})
    return {"regions": cols, "stories": [len(regions[r]) for r in cols], "rows": table}


def outlet_skipped(con, oid: str, days: int = 30, now: datetime | None = None) -> list[dict]:
    """Big stories this outlet did not carry that 2+ other outlets from its own country did (only while it was sending news)."""
    now = now or datetime.now(timezone.utc)
    since = _iso(now - timedelta(days=days))
    o = con.execute("SELECT country FROM outlets WHERE id=?", (oid,)).fetchone()
    if not o or not o[0]:
        return []
    stories, _ = _big_carriers(con, since)
    out = []
    for st in stories:
        r = con.execute("SELECT SUM(o.id=?) mine, COUNT(DISTINCT CASE WHEN o.country=? AND o.id<>? THEN o.id END) home "
                        "FROM story_articles sa JOIN articles a ON a.id=sa.article_id JOIN sources s ON s.id=a.source_id "
                        "JOIN outlets o ON o.id=s.outlet_id WHERE sa.story_id=?", (oid, o[0], oid, st["id"])).fetchone()
        if not r["mine"] and (r["home"] or 0) >= 2:
            active = con.execute("SELECT 1 FROM articles a JOIN sources s ON s.id=a.source_id WHERE s.outlet_id=? "
                                 "AND a.seen_at>=? AND a.seen_at<? LIMIT 1",
                                 (oid, st["first_seen"], _iso(_t(st["first_seen"]) + timedelta(days=2)))).fetchone()
            if active:
                out.append({"story_id": st["id"], "title": st["title"], "first_seen": st["first_seen"],
                            "outlets": st["outlets"], "home_outlets": r["home"]})
    return out[:40]

