"""The summary package Newsdesk pushes to worldmodel.

Written to out/summary.json (and served at /summary) every `summary_every_minutes`.
worldmodel reads only this, never the database. The format is versioned: a reader should
check `format` and ignore fields it does not know. Fields are only ever added within a format.

Format 1: top_stories (ids), stories (id -> compact story), entities (company/sector id -> story ids),
countries (ISO3 -> story ids), alerts, upcoming, war_updates, forecasts, week, people, highlights. Each story also carries up to EVENTS_PER_STORY of its
events (what happened, where, when, of what kind), most reported first, so a map can place it on a town.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from newsdesk import __version__, config

FORMAT = 1


TOP_HOURS = 72
TOP_N = 30
ENTITY_DAYS = 7
PER_ENTITY = 20
COUNTRY_DAYS = 3
PER_COUNTRY = 10
EVENTS_PER_STORY = 3


def _since(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")


def _events(con: sqlite3.Connection, ids: list[int]) -> dict[int, list[dict]]:
    """Up to EVENTS_PER_STORY events per story, most reported first (those naming a place before the rest)."""
    out: dict[int, list[dict]] = {}
    if not ids:
        return out
    q = ",".join("?" * len(ids))
    try:
        found = con.execute(f"SELECT story_id, summary, action, place, day, kind, countries, articles FROM events "
                            f"WHERE story_id IN ({q})", ids).fetchall()
    except sqlite3.OperationalError:     # an older database without the events columns
        return out
    for r in found:
        try:
            n = len(json.loads(r["articles"] or "[]"))
        except ValueError:
            n = 0
        place = (r["place"] or "").strip() or None
        out.setdefault(r["story_id"], []).append({
            "what": r["summary"] or r["action"], "place": place, "day": r["day"], "kind": r["kind"],
            "countries": [c for c in (r["countries"] or "").split(",") if c], "reports": n})
    for sid, evs in out.items():
        evs.sort(key=lambda e: (e["place"] is None, -e["reports"]))
        out[sid] = evs[:EVENTS_PER_STORY]
    return out


def build(con: sqlite3.Connection) -> dict:
    """The package as it stands: top stories, story ids per entity and per country, and each story once in `stories`.

    A reader polls this file (or GET /summary) instead of calling the API story by story."""
    from newsdesk import entities
    base = f"http://127.0.0.1:{config.API_PORT}"
    cols = entities.STORY_COLS
    top = con.execute(f"SELECT {cols} FROM stories st WHERE st.status<>'merged' AND st.last_seen>=? AND st.outlets>=2 "
                      "ORDER BY COALESCE(st.score,0) DESC, st.outlets DESC LIMIT ?", (_since(TOP_HOURS), TOP_N)).fetchall()
    keep: dict[int, sqlite3.Row] = {r["id"]: r for r in top}
    by_entity: dict[str, list[int]] = {}
    for r in con.execute(
            f"SELECT x.entity_id eid, {cols} FROM story_entities x JOIN stories st ON st.id=x.story_id "
            "WHERE st.status<>'merged' AND st.last_seen>=? ORDER BY x.entity_id, COALESCE(st.score,0) DESC, st.last_seen DESC",
            (_since(ENTITY_DAYS * 24),)):
        ids = by_entity.setdefault(r["eid"], [])
        if len(ids) < PER_ENTITY:
            ids.append(r["id"])
            keep.setdefault(r["id"], r)
    by_country: dict[str, list[int]] = {}
    for r in con.execute(f"SELECT {cols} FROM stories st WHERE st.status<>'merged' AND st.last_seen>=? AND st.outlets>=2 "
                         "AND st.countries IS NOT NULL AND st.countries<>'' ORDER BY COALESCE(st.score,0) DESC",
                         (_since(COUNTRY_DAYS * 24),)):
        added = False
        for c in r["countries"].split(","):
            ids = by_country.setdefault(c, [])
            if c and len(ids) < PER_COUNTRY:
                ids.append(r["id"])
                added = True
        if added:
            keep.setdefault(r["id"], r)
    stories = {}
    evs = _events(con, list(keep))
    for sid, r in keep.items():
        d = entities.story_row(con, {k: r[k] for k in r.keys() if k != "eid"}, base)
        d["events"] = evs.get(sid, [])
        stories[str(sid)] = d
    return {
        "format": FORMAT,
        "newsdesk_version": __version__,
        "made_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "api": base,
        "top_stories": [r["id"] for r in top],   # story ids, most important first (last 3 days, 2+ outlets)
        "stories": stories,                      # id -> headline, started/first/last seen, size, score, leaning, themes,
                                                 #       countries, entities, market_moving, outlet names, link,
                                                 #       events (what, place, day, kind, countries, reports)
        "entities": {k: v for k, v in sorted(by_entity.items())},  # entity id -> story ids (last 7 days, by score)
        "countries": {k: v for k, v in sorted(by_country.items()) if v},  # ISO3 -> story ids (last 3 days, by score)
        "alerts": _alerts(con, base),  # watched/pilot storylines, last 3 days: jump (far above its usual day), worse (much more bad news), due (item due in 48 h)
        "upcoming": _upcoming(con, base),  # next 30 days: dates, deadlines, expiries, threats, predictions named in the news
        "war_updates": _updates(con),  # Telegram posts of the last 24 h: countries, kind (escalation/calming/development/waiting); unchecked posts
        "forecasts": _forecasts(con, base),  # storyline id -> chances of escalating / calming / ending in 30 and 90 days
        "week": _week(con, base),  # the latest weekly report's short version (top, rising, quiet, found, AI write-up, link)
        "people": _people(con, base),  # ISO3 -> up to 5 most-named people/organisations of that country, last 7 days (id, kind, name, who, articles, link)
        "highlights": _highlights(con, base),  # Worth a look, last 24 h (or 3 days): kind, name, what, link, countries; under_covered ratios
    }


def _alerts(con, base: str) -> list[dict]:
    from newsdesk import upcoming
    return upcoming.recent_alerts(con, base=base)


def _upcoming(con, base: str) -> list[dict]:
    from newsdesk import upcoming
    return upcoming.for_summary(con, base)


def _updates(con) -> list[dict]:
    from newsdesk import updates
    return updates.latest(con, 24, limit=100, war_only=True)


def _forecasts(con, base: str) -> dict:
    from newsdesk import forecast
    return {str(f["id"]): {**f, "method": forecast.METHOD, "link": f"{base}/storyline/{f['id']}"} for f in forecast.latest(con)}


def _week(con, base: str) -> dict | None:
    from newsdesk import report
    r = con.execute("SELECT body FROM reports ORDER BY week DESC LIMIT 1").fetchone()
    return report.short(json.loads(r[0]), base) if r else None


def _people(con, base: str) -> dict:
    from newsdesk import learn
    try:
        got = learn.by_country(con)
    except sqlite3.OperationalError:   # an older database
        return {}
    return {c: [{**p, "link": f"{base}/who/{p['id']}"} for p in rows] for c, rows in sorted(got.items())}


def _highlights(con, base: str) -> dict | None:
    from newsdesk import highlights
    if not config.load_settings().get("highlights_on", True):
        return None
    try:
        return highlights.for_summary(con, base)
    except sqlite3.OperationalError:   # an older database
        return None


def write(con: sqlite3.Connection) -> dict:
    pkg = build(con)
    p = config.path("out", "summary.json")
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(pkg, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    return pkg


def read() -> dict | None:
    try:
        return json.loads(config.path("out", "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
