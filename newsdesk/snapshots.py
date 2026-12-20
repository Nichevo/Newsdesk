"""Storyline daily snapshots: one row per storyline per day, kept for good (never slimmed).

Articles older than `trim_after_days` lose their text and most of their sampling (see trim.py), so
the record of how a storyline grew and who covered it is written down day by day while the articles
are all there: articles, outlets, languages, coverage lanes (by ownership and by outlet lean), new
events, the force share in GDELT for its countries, and the day's biggest story. Days are UTC days;
a day is written once it is over. Turning points are days far above the storyline's usual size.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

BACKFILL_DAYS = 60       # most days written per run (the first run fills in the past)
TURN_TIMES = 3.0         # a day at least this many times the median of the 14 before ...
TURN_LEAST = 10          # ... and with at least this many articles is a turning point


def _lean_lane(v) -> str:
    if v is None:
        return "unknown"
    return "left" if v < -0.5 else "right" if v > 0.5 else "centre"


def day_rows(con, day: str) -> dict[int, dict]:
    nxt = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    out: dict[int, dict] = {}
    for r in con.execute(
            "SELECT ls.storyline_id lid, a.language, o.id oid, COALESCE(o.ownership,'unknown') own, o.lean "
            "FROM articles a JOIN story_articles sa ON sa.article_id=a.id JOIN storyline_stories ls ON ls.story_id=sa.story_id "
            "JOIN sources s ON s.id=a.source_id LEFT JOIN outlets o ON o.id=s.outlet_id "
            "WHERE a.seen_at>=? AND a.seen_at<? AND a.wire_of IS NULL", (day, nxt)):
        d = out.setdefault(r["lid"], {"articles": 0, "outlets": set(), "languages": set(), "ownership": {}, "lean": {}})
        d["articles"] += 1
        d["outlets"].add(r["oid"])
        d["languages"].add(r["language"])
        d["ownership"][r["own"]] = d["ownership"].get(r["own"], 0) + 1
        ln = _lean_lane(r["lean"])
        d["lean"][ln] = d["lean"].get(ln, 0) + 1
    return out


def write_day(con, day: str) -> int:
    rows = day_rows(con, day)
    nxt = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    for lid, d in rows.items():
        top = con.execute(
            "SELECT st.title FROM articles a JOIN story_articles sa ON sa.article_id=a.id JOIN stories st ON st.id=sa.story_id "
            "JOIN storyline_stories ls ON ls.story_id=st.id WHERE ls.storyline_id=? AND a.seen_at>=? AND a.seen_at<? "
            "GROUP BY st.id ORDER BY COUNT(*) DESC LIMIT 1", (lid, day, nxt)).fetchone()
        ev = con.execute("SELECT COUNT(*) FROM events e JOIN storyline_stories ls ON ls.story_id=e.story_id "
                         "WHERE ls.storyline_id=? AND e.day=?", (lid, day)).fetchone()[0]
        cs = [c for c in (con.execute("SELECT countries FROM storylines WHERE id=?", (lid,)).fetchone()[0] or "").split(",") if c]
        force = None
        if cs:
            g = con.execute(f"SELECT SUM(events), SUM(CASE WHEN quad=4 THEN events ELSE 0 END) FROM gdelt_daily "
                            f"WHERE day=? AND country IN ({','.join('?' * len(cs))})", (day, *cs)).fetchone()
            force = round(g[1] / g[0], 4) if g and g[0] else None
        lanes = {"outlets": len(d["outlets"]), "languages": len(d["languages"]),
                 "ownership": d["ownership"], "lean": d["lean"]}
        con.execute("INSERT OR REPLACE INTO snapshots(storyline_id, day, size, lanes, escalation, new_events, summary) "
                    "VALUES (?,?,?,?,?,?,?)", (lid, day, d["articles"], json.dumps(lanes), force, ev, top[0] if top else None))
    con.execute("INSERT OR REPLACE INTO snapshot_days(day, storylines, made_at) VALUES (?,?,?)",
                (day, len(rows), datetime.now(timezone.utc).isoformat(timespec="seconds")))
    return len(rows)


def run(con, s: dict, now: datetime | None = None) -> int:
    """Write the days that are over and not written yet (oldest first). Returns days written."""
    if not s.get("snapshots_on", True):
        return 0
    first = con.execute("SELECT MIN(seen_at) FROM articles").fetchone()[0]
    if not first:
        return 0
    today = (now or datetime.now(timezone.utc)).date()
    done = {r[0] for r in con.execute("SELECT day FROM snapshot_days")}
    d, n = date.fromisoformat(first[:10]), 0
    while d < today and n < BACKFILL_DAYS:
        if d.isoformat() not in done:
            write_day(con, d.isoformat())
            n += 1
        d += timedelta(days=1)
    return n


def for_storyline(con, lid: int, days: int = 365) -> list[dict]:
    rows = [dict(r) for r in con.execute(
        "SELECT day, size, lanes, escalation, new_events, summary FROM snapshots WHERE storyline_id=? "
        "AND day>=date('now', ?) ORDER BY day", (lid, f"-{int(days)} days"))]
    sizes: list[float] = []
    for r in rows:
        r["lanes"] = json.loads(r["lanes"] or "{}")
        before = sorted(sizes[-14:])
        med = before[len(before) // 2] if before else 0
        r["turning_point"] = bool(r["size"] >= TURN_LEAST and r["size"] >= TURN_TIMES * max(1, med) and len(before) >= 3)
        sizes.append(r["size"] or 0)
    return rows
