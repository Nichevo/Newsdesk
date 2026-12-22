"""How news moves: who reports first, claims that spread like a campaign, and who is suddenly linked.

First to report. Over the last FIRST_DAYS, stories that FIRST_LEAST or more outlets carried: the outlet with
the earliest article, and how many hours before the FIRST_LEAST-th outlet started it was. "Held up" is the share
of those first reports whose claims (as the events step read them) sit in no topic where versions differ.

Claims that spread. A claim version (events step: one topic, one version, with the outlets behind it) carried by
CAMPAIGN_OUTLETS or more state or party outlets within CAMPAIGN_HOURS of each other, and by no independent or public
outlet within CONFIRM_HOURS of the first, is labelled "likely campaign". Never shown as fact either way: the page
links each to its story, where every version is side by side.

Who is linked. Pairs of names (people, organisations, companies, countries) named in the same article this week
far more than in an average week of the LINK_WEEKS before.

No model; read from what is stored. Pages cache the results for a few minutes.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from itertools import combinations

FIRST_DAYS = 90
FIRST_LEAST = 5
FIRST_MIN_STORIES = 3
CAMPAIGN_OUTLETS = 3
CAMPAIGN_HOURS = 12
CONFIRM_HOURS = 48
CAMPAIGN_DAYS = 30
LINK_WEEKS = 8
LINK_LEAST = 8              # articles this week naming both
LINK_TOP_NAMES = 400        # names most named this week that are paired
STATE = ("state", "party")
INDEPENDENT = ("independent", "public")


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def _t(s: str) -> datetime:
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def first_to_report(con, days: int = FIRST_DAYS, now: datetime | None = None) -> list[dict]:
    from newsdesk import events
    now = now or datetime.now(timezone.utc)
    since = _iso(now - timedelta(days=days))
    per: dict[str, dict] = {}
    for st in con.execute("SELECT id FROM stories WHERE status<>'merged' AND outlets>=? AND first_seen>=?",
                          (FIRST_LEAST, since)).fetchall():
        rows = con.execute(
            "SELECT s.outlet_id o, MIN(a.seen_at) t, MIN(a.id) aid FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
            "JOIN sources s ON s.id=a.source_id WHERE sa.story_id=? AND a.wire_of IS NULL AND s.outlet_id IS NOT NULL "
            "GROUP BY s.outlet_id ORDER BY t", (st[0],)).fetchall()
        if len(rows) < FIRST_LEAST:
            continue
        first = rows[0]
        ahead = (_t(rows[FIRST_LEAST - 1]["t"]) - _t(first["t"])).total_seconds() / 3600
        d = per.setdefault(first["o"], {"outlet": first["o"], "first": 0, "hours": [], "read": 0, "held": 0})
        d["first"] += 1
        d["hours"].append(ahead)
        # its claims in this story: any in a topic where versions differ?
        ids = {r[0] for r in con.execute("SELECT a.id FROM story_articles sa JOIN articles a ON a.id=sa.article_id "
                                         "JOIN sources s ON s.id=a.source_id WHERE sa.story_id=? AND s.outlet_id=?",
                                         (st[0], first["o"]))}
        if not con.execute("SELECT 1 FROM claims WHERE story_id=? LIMIT 1", (st[0],)).fetchone():
            continue                       # not read by the events step yet
        ev = events.for_story(con, st[0])
        mine = [(t, c) for t, vs in ev["topics"].items() for c in vs if ids & set(c["articles"])]
        if mine:
            d["read"] += 1
            d["held"] += not any(t in ev["disputed"] for t, _ in mine)
    names = {r[0]: (r[1], r[2], r[3]) for r in con.execute("SELECT id, name, country, ownership FROM outlets")}
    out = []
    for d in per.values():
        if d["first"] < FIRST_MIN_STORIES:
            continue
        hs = sorted(d["hours"])
        n, c, own = names.get(d["outlet"], (d["outlet"], None, None))
        out.append({"outlet": d["outlet"], "name": n, "country": c, "ownership": own, "first": d["first"],
                    "hours_ahead": round(hs[len(hs) // 2], 1), "read": d["read"],
                    "held_up": round(100 * d["held"] / d["read"]) if d["read"] else None})
    return sorted(out, key=lambda d: -d["first"])


def campaigns(con, days: int = CAMPAIGN_DAYS, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    since = _iso(now - timedelta(days=days))
    out = []
    for c in con.execute("SELECT c.id, c.story_id, c.topic, c.kind, c.what, c.claimed_by, c.articles, st.title FROM claims c "
                         "JOIN stories st ON st.id=c.story_id WHERE c.first_said>=? AND st.status<>'merged'", (since,)).fetchall():
        ids = json.loads(c["articles"] or "[]")
        if len(ids) < CAMPAIGN_OUTLETS:
            continue
        q = ",".join("?" * len(ids))
        arts = con.execute(f"SELECT a.seen_at t, o.id o, o.ownership own, o.country c, a.language l FROM articles a "
                           f"JOIN sources s ON s.id=a.source_id JOIN outlets o ON o.id=s.outlet_id WHERE a.id IN ({q})", ids).fetchall()
        state = {}
        for a in arts:
            if a["own"] in STATE and (a["o"] not in state or a["t"] < state[a["o"]]["t"]):
                state[a["o"]] = a
        if len(state) < CAMPAIGN_OUTLETS:
            continue
        ts = sorted(_t(a["t"]) for a in state.values())
        window = next((ts[i:i + CAMPAIGN_OUTLETS] for i in range(len(ts) - CAMPAIGN_OUTLETS + 1)
                       if ts[i + CAMPAIGN_OUTLETS - 1] - ts[i] <= timedelta(hours=CAMPAIGN_HOURS)), None)
        if not window:
            continue
        start = ts[0]
        indep = [a for a in arts if a["own"] in INDEPENDENT and _t(a["t"]) <= start + timedelta(hours=CONFIRM_HOURS)]
        if indep:
            continue
        hours = (window[-1] - window[0]).total_seconds() / 3600
        others = con.execute("SELECT COUNT(*) FROM claims WHERE story_id=? AND topic=? AND id<>?",
                             (c["story_id"], c["topic"], c["id"])).fetchone()[0]
        out.append({"claim_id": c["id"], "story_id": c["story_id"], "title": c["title"], "topic": c["topic"], "what": c["what"],
                    "kind": c["kind"], "by": c["claimed_by"], "state_outlets": len(state),
                    "countries": len({a["c"] for a in state.values() if a["c"]}),
                    "languages": len({a["l"] for a in state.values() if a["l"]}), "hours": round(hours, 1),
                    "first": _iso(start), "other_versions": others})
    return sorted(out, key=lambda d: d["first"], reverse=True)


def links(con, now: datetime | None = None, top: int = 25) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    week = _iso(now - timedelta(days=7))
    lo = _iso(now - timedelta(days=7 * (LINK_WEEKS + 1)))
    names = [r[0] for r in con.execute(
        "SELECT m.entity_id FROM mentions m JOIN articles a ON a.id=m.article_id WHERE a.seen_at>=? AND a.wire_of IS NULL "
        "GROUP BY m.entity_id ORDER BY COUNT(*) DESC LIMIT ?", (week, LINK_TOP_NAMES))]
    if len(names) < 2:
        return []
    keep = set(names)
    arts: dict[int, tuple[bool, set[str]]] = {}
    q = ",".join("?" * len(names))
    for r in con.execute(f"SELECT m.article_id, m.entity_id, a.seen_at>=? recent FROM mentions m JOIN articles a ON a.id=m.article_id "
                         f"WHERE m.entity_id IN ({q}) AND a.seen_at>=? AND a.wire_of IS NULL", (week, *names, lo)):
        arts.setdefault(r[0], (bool(r[2]), set()))[1].add(r[1])
    now_c: dict[tuple, int] = {}
    before: dict[tuple, int] = {}
    for recent, es in arts.values():
        es = sorted(es & keep)
        if len(es) > 12:          # long lists of names (round-ups) say little about links
            continue
        for p in combinations(es, 2):
            if recent:
                now_c[p] = now_c.get(p, 0) + 1
            else:
                before[p] = before.get(p, 0) + 1
    first = con.execute("SELECT MIN(seen_at) FROM articles").fetchone()[0]
    weeks = max(1.0, min(LINK_WEEKS, (_t(week) - _t(first)).days / 7)) if first else 1.0
    label = {r[0]: r[1] for r in con.execute(f"SELECT id, name FROM entities WHERE id IN ({q})", names)}
    out = []
    for p, n in now_c.items():
        if n < LINK_LEAST:
            continue
        usual = before.get(p, 0) / weeks
        out.append({"a": p[0], "b": p[1], "a_name": label.get(p[0], p[0]), "b_name": label.get(p[1], p[1]), "articles": n,
                    "usual": round(usual, 1), "times": round(n / max(usual, 1), 1)})
    out.sort(key=lambda d: (-d["times"], -d["articles"]))
    return out[:top]
