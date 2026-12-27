"""Worth a look: the best finds of the analysis pages, brought to where they are seen.

The Desk panel, the /worth page, the weekly report's "What we found" section and summary.json all use
collect(), which only reads what the worker and the analysis pages already work out. Kinds:

* signs: big stories that broke in the window and had early signs LEAD_LEAST days or more before
* blind: big stories the home country's media did not carry (highlights_home, default NZL)
* campaign: the same claim from several state or party outlets with no independent outlet confirming it
* link: two names together far more often this week than in their usual week
* under: countries with the least news for their share of harm (conflict deaths, displacement)
* first: the outlet that was first on the most stories that grew big
* newface: a person or organisation first seen in the window, already in stories with NEWFACE_OUTLETS+ outlets
* searched: a big search (Google Trends, China's hot lists) that no story from two or more of our outlets is about

Each kind gives its top items only; a kind with nothing worth showing is left out.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

KINDS = {"signs": "Early signs", "blind": "Blind spot", "campaign": "Likely campaign", "link": "New link",
         "under": "Under-covered", "first": "First to report", "newface": "New face", "searched": "Searched, not covered"}
PAGES = {"signs": "/signs", "blind": "/signs?tab=blind", "campaign": "/spread", "link": "/spread",
         "under": "/figures", "first": "/spread", "newface": "/people?new=1", "searched": "/trending?cover=none"}
LEAD_LEAST = 2          # days of warning before an early sign counts
LINK_TIMES = 3          # a link this many times its usual week
UNDER_RATIO = 0.5       # under-covered: news share at most half of the harm share
FIRST_DAYS = 7
NEWFACE_OUTLETS = 10    # a person or organisation first seen in the window and named in stories with this many outlets


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _t(s: str) -> datetime:
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _signs(con, a: str, b: str, top: int) -> tuple[list[dict], int, int]:
    rows = con.execute(
        "SELECT b.story_id, b.broke_at, b.first_sign_at, b.signs, b.checked_at, st.title, st.outlets FROM big_stories b "
        "JOIN stories st ON st.id=b.story_id WHERE b.broke_at>=? AND b.broke_at<?", (a, b)).fetchall()
    out = []
    for r in rows:
        if not r["checked_at"] or not r["first_sign_at"]:
            continue
        lead = (_t(r["broke_at"]) - _t(r["first_sign_at"])).total_seconds() / 86400
        if lead < LEAD_LEAST:
            continue
        first = con.execute("SELECT kind, outlet, what FROM early_signs WHERE story_id=? ORDER BY at LIMIT 1",
                            (r["story_id"],)).fetchone()
        out.append({"story_id": r["story_id"], "title": r["title"], "broke_at": r["broke_at"], "lead_days": round(lead, 1),
                    "signs": r["signs"], "outlets": r["outlets"],
                    "first": dict(first) if first else None})
    out.sort(key=lambda d: (-d["lead_days"], -(d["outlets"] or 0)))
    return out[:top], len(out), len(rows)


def _blind(con, home: str, a: str, b: str, end: datetime, days: float, top: int) -> tuple[list[dict], int]:
    from newsdesk import signs
    d = signs.blind_spots(con, home, days=max(1, round(days)), now=end)
    rows = [r for r in d["stories"] if r["status"] == "none" and a <= (r["first_seen"] or "") < b]
    return rows[:top], len(rows)


def _campaigns(con, a: str, end: datetime, days: float, top: int) -> tuple[list[dict], int]:
    from newsdesk import spread
    rows = [r for r in spread.campaigns(con, days=max(1, round(days)), now=end) if r["first"] >= a]
    return rows[:top], len(rows)


def _links(con, end: datetime, top: int) -> tuple[list[dict], int]:
    from newsdesk import spread
    rows = [r for r in spread.links(con, now=end) if r["times"] >= LINK_TIMES]
    return rows[:top], len(rows)


def _under(con, top: int, fig: dict | None) -> tuple[list[dict], int]:
    from newsdesk import against
    d = against.under_covered(con, fig=fig)
    names = {r[0][8:]: r[1] for r in con.execute("SELECT id, name FROM entities WHERE kind='country'")}
    rows = [{**r, "name": names.get(r["country"], r["country"])} for r in d["rows"] if r["ratio"] <= UNDER_RATIO]
    return rows[:top], len(rows)


def _first(con, end: datetime, top: int) -> tuple[list[dict], int]:
    from newsdesk import spread
    rows = spread.first_to_report(con, days=FIRST_DAYS, now=end)
    return rows[:top], len(rows)


def _newface(con, a: str, b: str, top: int) -> tuple[list[dict], int]:
    out = []
    for r in con.execute("SELECT entity_id, kind, name, description, norms, first_seen FROM profiles "
                         "WHERE first_seen>=? AND first_seen<?", (a, b)).fetchall():
        norms = json.loads(r["norms"])
        q = ",".join("?" * len(norms))
        n = con.execute(f"SELECT COUNT(DISTINCT s.outlet_id) FROM names_seen ns JOIN story_articles sa ON sa.story_id=ns.story_id "
                        f"JOIN articles x ON x.id=sa.article_id JOIN sources s ON s.id=x.source_id WHERE ns.norm IN ({q})",
                        norms).fetchone()[0]
        if n >= NEWFACE_OUTLETS:
            out.append({"entity_id": r["entity_id"], "kind": r["kind"], "name": r["name"], "who": r["description"],
                        "outlets": n, "first_seen": r["first_seen"]})
    out.sort(key=lambda d: -d["outlets"])
    return out[:top], len(out)


def _searched(con, a: str, b: str, top: int) -> tuple[list[dict], int]:
    from newsdesk import trending
    rows = trending.uncovered(con, a, b, top=50)
    return rows[:top], len(rows)


def collect(con, start: datetime, end: datetime, s: dict | None = None, top: int = 2, fig: dict | None = None) -> dict:
    """The finds between start and end. Returns {"from", "to", "kinds": [{kind, name, page, count, items}], "counts"}."""
    from newsdesk import config, translate
    s = s or config.load_settings()
    want = [k for k in (s.get("highlights_kinds") or list(KINDS)) if k in KINDS]
    home = (s.get("highlights_home") or "NZL").upper()[:3]
    a, b = _iso(start), _iso(end)
    days = (end - start).total_seconds() / 86400
    out, counts = [], {}
    for k in want:
        try:
            if k == "signs":
                items, n, big = _signs(con, a, b, top)
                counts["big"] = big
            elif k == "blind":
                items, n = _blind(con, home, a, b, end, days + 2, top)
            elif k == "campaign":
                items, n = _campaigns(con, a, end, days, top)
            elif k == "link":
                items, n = _links(con, end, top)
            elif k == "under":
                items, n = _under(con, top, fig)
            elif k == "newface":
                items, n = _newface(con, a, b, top)
            elif k == "searched":
                items, n = _searched(con, a, b, top)
            else:
                items, n = _first(con, end, 1)
        except Exception:     # a part whose tables are missing or empty in an older database
            items, n = [], 0
        counts[k] = n
        for it in items:
            if it.get("story_id") and it.get("title"):      # a story named after a foreign headline
                it["title"] = translate.english_title(con, it["title"], story_id=it["story_id"])
        if items:
            out.append({"kind": k, "name": KINDS[k], "page": PAGES[k], "count": n, "items": items})
    return {"from": a, "to": b, "home": home, "kinds": out, "counts": counts}


def latest(con, hours: float = 24, s: dict | None = None, top: int = 2, now: datetime | None = None) -> dict:
    """The last `hours`; when nothing was found in them, the last 3 days (marked `wider`)."""
    now = now or datetime.now(timezone.utc)
    got = collect(con, now - timedelta(hours=hours), now, s, top)
    if not got["kinds"]:
        got = collect(con, now - timedelta(days=3), now, s, top)
        got["wider"] = True
    return got


def line(k: dict, it: dict) -> str:
    """One plain-text line for an item (the weekly write-up prompt, summary.json and worldmodel)."""
    kind = k["kind"]
    if kind == "signs":
        return f'{it["title"]}: the first signs came {_n(it["lead_days"], "day")} before it was big news'
    if kind == "blind":
        return f'{it["title"]}: in {_n(it["outlets"], "outlet")}, but none in your own country'
    if kind == "campaign":
        return (f'{it["what"] or it["title"]}: said by {_n(it["state_outlets"], "state or party outlet")} within {_n(max(1, it["hours"]), "hour")}, '
                "and no independent outlet confirms it")
    if kind == "link":
        return f'{it["a_name"]} and {it["b_name"]} are in the news together far more than usual: {_n(it["articles"], "article")} this week, usually {it["usual"]:.0f}'
    if kind == "under":
        return f'{it["name"]} has {it["harm"]:.0f}% of the world\'s conflict deaths and displaced people, but {it["news"]:.1f}% of the news'
    if kind == "newface":
        return f'{it["name"]}{" (" + it["who"] + ")" if it.get("who") else ""} is new in the news, named by {_n(it["outlets"], "outlet")}'
    if kind == "searched":
        size = f'{it["traffic"]:,}+ searches' if it["traffic"] else f'number {it["best_rank"]} on {it["list_name"]}'
        return f'{it["english"]} is a top search in {it["place_name"]} ({size}), but no story two or more outlets carry is about it'
    return f'{it["name"]} was first on {_n(it["first"], "big story", "big stories")} this week, usually {_n(max(1, it["hours_ahead"]), "hour")} ahead'


def _n(n: float, one: str, many: str = "") -> str:
    """1 day, 6 days."""
    return f"{n:.0f} {one if round(n) == 1 else many or one + 's'}"


def link_of(k: dict, it: dict, base: str = "") -> str:
    kind = k["kind"]
    if kind in ("signs", "blind", "campaign"):
        return f'{base}/story/{it["story_id"]}'
    if kind == "link":
        return f'{base}/search?q={quote(it["a_name"] + " " + it["b_name"])}'
    if kind == "under":
        return f'{base}/figures'
    if kind == "newface":
        return f'{base}/who/{quote(it["entity_id"])}'
    if kind == "searched":
        return f'{base}/trending?place={it["place"]}'
    return f'{base}/outlet/{it["outlet"]}'


def for_summary(con, base: str, s: dict | None = None) -> dict:
    """The last 24 hours (or 3 days) for summary.json: kind, line, link, countries."""
    got = latest(con, s=s, top=3)
    rows = []
    for k in got["kinds"]:
        for it in k["items"]:
            c = []
            if k["kind"] == "under":
                c = [it["country"]]
            elif k["kind"] == "searched":
                c = [it["place"]]
            elif k["kind"] == "newface":
                r = con.execute("SELECT countries FROM profiles WHERE entity_id=?", (it["entity_id"],)).fetchone()
                c = [x for x in ((r[0] if r else "") or "").split(",") if x]
            elif k["kind"] in ("signs", "blind", "campaign"):
                r = con.execute("SELECT countries FROM stories WHERE id=?", (it["story_id"],)).fetchone()
                c = [x for x in ((r[0] if r else "") or "").split(",") if x]
            rows.append({"kind": k["kind"], "name": k["name"], "what": line(k, it), "link": link_of(k, it, base),
                         "countries": c})
    under = []
    try:
        from newsdesk import against
        under = [{"country": r["country"], "ratio": r["ratio"], "harm": r["harm"], "news": r["news"]}
                 for r in against.under_covered(con)["rows"]]
    except Exception:
        pass
    return {"from": got["from"], "to": got["to"], "home": got["home"], "items": rows, "under_covered": under}
