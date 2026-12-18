"""Measuring the sources: what is normal for each, and which have gone quiet.

normal_per_day = the median of new articles a day over the last 14 full days (days with no
successful fetch are left out). A source whose last 24 hours give under a quarter of its
normal (and normal is at least 4) is marked quiet_since; it clears when it recovers.
"""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone


def run(con, s: dict, at: datetime | None = None) -> int:
    at = at or datetime.now(timezone.utc)
    today = at.date()
    start = (today - timedelta(days=14)).isoformat()
    day_ago = (at - timedelta(hours=24)).isoformat(timespec="seconds")
    rows = con.execute(
        "SELECT source_id, substr(started_at,1,10) d, SUM(new_items) n, SUM(error IS NULL) ok FROM fetches "
        "WHERE started_at>=? AND started_at<? GROUP BY source_id, d", (start, today.isoformat())).fetchall()
    per: dict[str, list[int]] = {}
    for r in rows:
        if r["ok"]:
            per.setdefault(r["source_id"], []).append(r["n"] or 0)
    recent = {r[0]: r[1] or 0 for r in con.execute(
        "SELECT source_id, SUM(new_items) FROM fetches WHERE started_at>=? GROUP BY source_id", (day_ago,))}
    n = 0
    with con:
        for src in con.execute("SELECT id, quiet_since FROM sources WHERE on_=1").fetchall():
            days = per.get(src["id"])
            normal = statistics.median(days) if days else None
            quiet = normal is not None and normal >= 4 and recent.get(src["id"], 0) < normal / 4
            con.execute("UPDATE sources SET normal_per_day=?, quiet_since=? WHERE id=?",
                        (normal, (src["quiet_since"] or at.isoformat(timespec="seconds")) if quiet else None, src["id"]))
            n += 1
    return n


def by_language(con, days: int = 7) -> list[dict]:
    """New articles per language per day, for the Desk."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    return [dict(r) for r in con.execute(
        "SELECT substr(seen_at,1,10) day, COALESCE(language,'?') language, COUNT(*) n, SUM(wire_of IS NOT NULL) copies "
        "FROM articles WHERE seen_at>=? GROUP BY day, language ORDER BY day, language", (since,))]
